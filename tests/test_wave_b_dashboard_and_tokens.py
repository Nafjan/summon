from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from summon_core.contract import dispatch_verb, execute_task, open_store
from summon_core.digest import clean_dialogue_text, extract_failure_excerpt, redact_secrets, strip_ansi
from summon_core.store import SCHEMA_REV, Store
from summon_surfaces.mcp_server import handle_rpc, serialize_rpc
from summon_surfaces.status_ro import build_server


def test_digest_ansi_redaction_and_failure_excerpt() -> None:
    raw = "\x1b[32mRunning...\x1b[0m\r\x1b[31mError: bad token sk-1234567890abcdef1234\x1b[0m"
    assert strip_ansi(raw) == "Error: bad token sk-1234567890abcdef1234"
    secret_txt = (
        "key=sk-1234567890abcdef1234 "
        "auth='Bearer eyJhbGciOiJIUzI1NiJ9.abcdef' "
        "api_key='supersecretvalue123' "
        "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"
    )
    red = redact_secrets(secret_txt)
    assert "sk-1234567890" not in red
    assert "eyJhbGciOi" not in red
    assert "supersecretvalue123" not in red
    assert "BEGIN PRIVATE KEY" not in red
    assert "api_key='<redacted>'" in red

    noisy = "\n".join(
        ["--- STDOUT ---"]
        + [f"ok line {i}" for i in range(40)]
        + ["def test_x():", "    assert 1 == 2", "AssertionError: boom with sk-abcdef1234567890abcd"]
        + [f"after {i}" for i in range(3)]
    )
    ex = extract_failure_excerpt(noisy, max_chars=240)
    assert "AssertionError" in ex and "sk-abcdef1234567890" not in ex and len(ex) <= 240
    assert clean_dialogue_text("a" * 50, max_chars=25).endswith("...(truncated)")


def test_schema_rev5_dialogue_migration_and_readonly_rev4_fallback(tmp_path: Path) -> None:
    db = tmp_path / "rev4.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE account(alias TEXT PRIMARY KEY, cli TEXT NOT NULL, profile TEXT NOT NULL UNIQUE, slots INTEGER NOT NULL DEFAULT 2, auth TEXT NOT NULL DEFAULT 'unknown', auth_expires_ms INTEGER, quota_json TEXT NOT NULL DEFAULT '[]', policy_json TEXT NOT NULL DEFAULT '{}');"
        "CREATE TABLE task(id INTEGER PRIMARY KEY, parent INTEGER, state TEXT NOT NULL DEFAULT 'queued', spec_json TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, due INTEGER, head TEXT, reason TEXT, note TEXT NOT NULL DEFAULT '', date_moves INTEGER NOT NULL DEFAULT 0, worktree TEXT, session_json TEXT, dirty_files INTEGER NOT NULL DEFAULT 0, ruling_rev INTEGER NOT NULL DEFAULT 0);"
        "INSERT INTO task(id, state, spec_json, created) VALUES (1, 'queued', '{}', 1);"
        "PRAGMA user_version = 4;"
    )
    conn.close()

    with Store(db, read_only=True) as ro:
        assert ro.list_dialogue(1) == []

    with Store(db) as st:
        assert int(st.query_one("PRAGMA user_version")[0]) == SCHEMA_REV
        assert st.query_one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dialogue'") is not None
        st.append_dialogue(1, "user", "hello")
        assert [d["role"] for d in st.list_dialogue(1)] == ["user"]


def test_clean_dialogue_capture_diff_stat_and_failure_excerpt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment: None,
) -> None:
    from summon_adapters.base import AuthStatus, ParsedTurn, StreamEvent, TurnCommand, TurnRequest

    monkeypatch.setattr("summon_core.runner.probe_cli_version_cached", lambda _c: None)
    monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})

    repo = tmp_path / "repo_wb"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    sr = repo / ".summon"

    class _ChatStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "none"
        def build_command(self, req: TurnRequest) -> TurnCommand:
            script = (
                "import json, pathlib\n"
                "pathlib.Path('a.txt').write_text('one\\ntwo\\n', encoding='utf-8')\n"
                "print(json.dumps({'kind':'tool_start','tool':'bash','noise':'TOOL_DUMP_123'}))\n"
                "print(json.dumps({'kind':'tool_end'}))\n"
                "print(json.dumps({'kind':'text','text':'Clean answer with api_key=supersecret12345'}))\n"
                "print(json.dumps({'kind':'result'}))\n"
            )
            return TurnCommand(argv=[sys.executable, "-c", script])
        def parse_event(self, ln: str) -> StreamEvent | None:
            d = json.loads(ln)
            return StreamEvent(d["kind"], text=d.get("text"), tool_name=d.get("tool"))
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(
                ok=True, text="Clean answer with api_key=supersecret12345",
                summary="done", served_model="m1", served_vendor="anthropic", proof="reported",
            )
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")
        tid = st.add_task({
            "prompt": "Update a.txt with token sk-0123456789abcdefgh",
            "cwd": str(repo), "write": True, "cli": "claude", "account": "a1",
            "check": [sys.executable, "-c", "import sys; print('\\x1b[31mAssertionError: check boom\\x1b[0m'); sys.exit(1)"],
        })
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _ChatStub())
            res = execute_task(st, tid, sr)

    assert res["ok"] is False and res["state"] == "failed"
    assert res["diff"]["files"] == 1 and res["diff"]["ins"] == 1 and res["diff"]["del"] == 0
    assert res["diff"]["paths"] == ["a.txt"]
    assert "AssertionError: check boom" in res["excerpt"] and "\x1b" not in res["excerpt"]

    sres = dispatch_verb("send", {"recipient": tid, "body": "Follow up note", "cwd": str(repo)}, state_root=sr)
    assert sres["ok"] is True

    with open_store(sr) as st:
        dlg = st.list_dialogue(tid)
    assert [d["role"] for d in dlg] == ["user", "assistant", "operator"]
    assert "sk-0123456789" not in dlg[0]["text"]
    assert "TOOL_DUMP_123" not in dlg[1]["text"]
    assert "Clean answer" in dlg[1]["text"] and "supersecret12345" not in dlg[1]["text"]
    assert dlg[2]["text"] == "Follow up note"


def test_dashboard_visibility_security_and_opt_in_conversations(tmp_path: Path) -> None:
    sr = tmp_path / ".summon"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=2, auth="authenticated")
        tid = st.add_task({"prompt": "SECRET_PROMPT_BODY", "cwd": str(tmp_path), "cli": "claude"})
        st.append_dialogue(tid, "user", "SECRET_PROMPT_BODY")
        st.append_dialogue(tid, "assistant", "Clean reply <script>alert(1)</script>")

    with pytest.raises(ValueError, match="loopback"):
        build_server(sr, host="0.0.0.0", port=0, show_conversations=True)

    # Default: conversations off, no prompt leak, /task/* and /logs/* return 404
    srv = build_server(sr, host="127.0.0.1", port=0, show_conversations=False)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status.json", timeout=3) as r:
            snap = json.loads(r.read().decode("utf-8"))
            assert "frame-ancestors 'none'" in (r.headers.get("Content-Security-Policy") or "")
        assert snap["conversations_enabled"] is False
        assert "resources" in snap and "tasks" in snap and "hotspots" in snap and "holds" in snap
        assert "SECRET_PROMPT_BODY" not in json.dumps(snap)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
            html_body = r.read().decode("utf-8")
        assert "Agents &amp; Tasks" in html_body and "Accounts" in html_body and "SECRET_PROMPT_BODY" not in html_body
        for blocked in (f"/task/{tid}", f"/task/{tid}.json", "/logs/1"):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{blocked}", timeout=3)
            assert exc.value.code == 404
        req = urllib.request.Request(f"http://127.0.0.1:{port}/status.json", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=3)
        assert exc.value.code == 405
    finally:
        srv.shutdown()
        srv.server_close()

    # Opt-in: conversations on loopback expose escaped dialogue
    srv2 = build_server(sr, host="127.0.0.1", port=0, show_conversations=True)
    port2 = srv2.server_address[1]
    th2 = threading.Thread(target=srv2.serve_forever, daemon=True)
    th2.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port2}/task/{tid}.json", timeout=3) as r:
            conv = json.loads(r.read().decode("utf-8"))
        assert len(conv["dialogue"]) == 2
        with urllib.request.urlopen(f"http://127.0.0.1:{port2}/task/{tid}", timeout=3) as r:
            chtml = r.read().decode("utf-8")
        assert "Clean reply" in chtml and "<script>alert(1)</script>" not in chtml
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_sparse_mcp_wire_and_grouped_fleet_failures(tmp_path: Path) -> None:
    sr = tmp_path / ".summon"
    with open_store(sr) as st:
        for i in range(20):
            tid = st.add_task({"title": f"fail-{i}", "prompt": "p", "cwd": str(tmp_path)})
            st.set_task_state(tid, "failed", reason="rate_limited")
        for i in range(2):
            tid = st.add_task({"title": f"run-{i}", "prompt": "p", "cwd": str(tmp_path)})
            st.set_task_state(tid, "running")

    tl = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert len(serialize_rpc(tl).encode("utf-8")) < 2500

    call = handle_rpc({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "summon_status", "arguments": {"cwd": str(tmp_path)}},
    })
    assert call["result"]["isError"] is False
    raw_text = call["result"]["content"][0]["text"]
    payload = json.loads(raw_text)
    assert all(v is not None for v in payload.values())
    assert '"exit_code":null' not in raw_text and '"head":null' not in raw_text
    assert payload["failure_groups"][0]["count"] == 20
    assert payload["failure_groups"][0]["reason"] == "rate_limited"
    running_seen = [t for t in payload["tasks"] if t["state"] == "running"]
    failed_seen = [t for t in payload["tasks"] if t["state"] == "failed"]
    assert len(running_seen) == 2 and len(failed_seen) == 3

    # Verify nested null values inside events are preserved (not stripped)
    with open_store(sr) as st:
        tid_ev = st.add_task({"title": "ev", "prompt": "p", "cwd": str(tmp_path)})
        st.append_event("attempt.end", {"attempt_id": 1, "spawned": False, "cleanup_verified": None}, task_id=tid_ev)
    ev_call = handle_rpc({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "summon_status", "arguments": {"cwd": str(tmp_path), "show": tid_ev, "events": 5}},
    })
    ev_payload = json.loads(ev_call["result"]["content"][0]["text"])
    end_ev = [e for e in ev_payload["events"] if e["kind"] == "attempt.end"][-1]
    assert end_ev["data"]["cleanup_verified"] is None
