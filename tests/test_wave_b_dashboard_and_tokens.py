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


@pytest.mark.parametrize("fault_kind", ["dialogue_insert", "lease_insert", "pin_update"])
def test_rejected_write_preserves_session_and_blocks_requeue_and_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault_kind: str,
) -> None:
    from summon_adapters.base import AuthStatus, ParsedTurn, TurnCommand, TurnRequest
    from summon_core.capacity import admit_and_reserve
    import summon_core.runner as runner_mod

    sid = f"late-sess-{fault_kind}"

    class _LateSessionStub:
        name = "codex"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CODEX_HOME"

        def build_command(self, req: TurnRequest) -> TurnCommand:
            return TurnCommand(argv=[sys.executable, "-c", "print('ok')"], env={}, stdin_text=None)

        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(ok=True, text="final prose", summary="ok", session_id=sid, proof="absent")

        def probe_auth(self, account_home: str | None = None) -> AuthStatus:
            return AuthStatus("authenticated", "ok")

        def probe_quota(self, account_home: str | None = None) -> list:
            return []

    stub = _LateSessionStub()
    orig_spawn = runner_mod.spawn_contained

    def _uncontained_spawn(*a, **k):
        cp = orig_spawn(*a, **k)
        cp.contained = False
        return cp

    monkeypatch.setattr("summon_core.capacity.get_adapter", lambda _n: stub)
    monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: stub)
    monkeypatch.setattr(runner_mod, "spawn_contained", _uncontained_spawn)
    monkeypatch.setattr(runner_mod, "stop_tree", lambda *_a, **_k: False)

    sr = tmp_path / ".summon"
    with open_store(sr) as st:
        st.upsert_account("a1", "codex", "default:codex", slots=2, auth="authenticated")
        tid = st.add_task({"title": "ro-fault", "prompt": "p", "cwd": str(tmp_path), "cli": "codex"})
        if fault_kind == "dialogue_insert":
            st._conn.execute(
                "CREATE TRIGGER fail_dlg BEFORE INSERT ON dialogue WHEN NEW.role = 'assistant' "
                "BEGIN SELECT RAISE(ABORT, 'dlg boom'); END"
            )
        elif fault_kind == "lease_insert":
            st._conn.execute(
                "CREATE TRIGGER fail_lease BEFORE INSERT ON lease "
                "BEGIN SELECT RAISE(ABORT, 'lease boom'); END"
            )
        else:
            st._conn.execute(
                "CREATE TRIGGER fail_pin BEFORE UPDATE ON lease "
                "BEGIN SELECT RAISE(ABORT, 'pin boom'); END"
            )
        st._conn.commit()
        res = execute_task(st, tid, sr, repo_cwd=tmp_path)
        assert res["state"] == "unknown"
        assert res.get("resume_ref") == sid
        att = st.query_one("SELECT resume_ref, phase FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,))
        assert att["resume_ref"] == sid and att["phase"] == "cleanup_unverified"
        ev = st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq DESC LIMIT 1", (tid,))
        assert json.loads(ev["data_json"])["session_id"] == sid
        rq = dispatch_verb("task", {"action": "requeue", "title": str(tid), "cwd": str(tmp_path)}, state_root=sr)
        assert rq["ok"] is False
        t2 = st.add_task({"title": "rival", "prompt": "p", "cwd": str(tmp_path), "cli": "codex", "resume_ref": sid})
        dec, aid2, _ = admit_and_reserve(st, t2, "sup:1", lease_resource=f"session:codex:{sid}")
        assert dec.action == "hold" and aid2 is None


def test_dialogue_excludes_stderr_and_truncated_tool_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from summon_adapters.base import AuthStatus, ParsedTurn, StreamEvent, TurnCommand, TurnRequest

    class _ErrStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"

        def __init__(self, mode: str) -> None:
            self.mode = mode

        def build_command(self, req: TurnRequest) -> TurnCommand:
            code = "import sys; sys.stderr.write('STDERR_NOISE\\n'); sys.exit(1)" if self.mode == "stderr" else "print('{\"tool\":\"dump\"}')"
            return TurnCommand(argv=[sys.executable, "-c", code], env={}, stdin_text=None)

        def parse_event(self, line: str) -> StreamEvent | None:
            return StreamEvent("tool_start", tool_name="bash") if self.mode == "tool" else None

        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            if self.mode == "stderr":
                return ParsedTurn(ok=False, text=stderr.strip(), summary=stderr.strip(), error_kind="provider_error")
            return ParsedTurn(ok=False, text=stdout.strip(), summary="missing result", error_kind="no_result_event")

        def probe_auth(self, account_home: str | None = None) -> AuthStatus:
            return AuthStatus("authenticated", "ok")

        def probe_quota(self, account_home: str | None = None) -> list:
            return []

    sr = tmp_path / ".summon"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=2, auth="authenticated")
        for mode in ("stderr", "tool"):
            stub = _ErrStub(mode)
            monkeypatch.setattr("summon_core.capacity.get_adapter", lambda _n, s=stub: s)
            monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n, s=stub: s)
            tid = st.add_task({"title": f"m-{mode}", "prompt": "hi", "cwd": str(tmp_path), "cli": "claude"})
            execute_task(st, tid, sr, repo_cwd=tmp_path)
            asst = [d for d in st.list_dialogue(tid) if d["role"] == "assistant"]
            assert asst == []


def test_ordinary_dashboard_hides_failed_answer_text(tmp_path: Path) -> None:
    sr = tmp_path / ".summon"
    leak = "SECRET_FAILED_ANSWER_BODY_999"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=2, auth="authenticated")
        tid = st.add_task({"title": "safe-title", "prompt": "p", "cwd": str(tmp_path), "cli": "claude"})
        st.set_task_state(tid, "failed", reason=leak)
        st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, error, error_sig) VALUES (?, 'a1', 1, 2, 'provider_error', ?)",
            (tid, leak),
        )
        st._conn.execute("INSERT INTO hold(kind, target, reason, active, created) VALUES ('cooldown', 'a1', ?, 1, 1)", (leak,))
        st._conn.commit()
    srv = build_server(sr, host="127.0.0.1", port=0, show_conversations=False)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status.json", timeout=3) as r:
            snap_txt = r.read().decode("utf-8")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
            html_txt = r.read().decode("utf-8")
        assert leak not in snap_txt and leak not in html_txt
    finally:
        srv.shutdown()
        srv.server_close()


def test_two_connection_session_reservation_blocked_before_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from summon_adapters.base import AuthStatus, ParsedTurn, TurnCommand, TurnRequest
    from summon_core.capacity import admit_and_reserve
    import summon_core.runner as runner_mod

    sid = "race-sess-2conn"

    class _LateSessionStub:
        name = "codex"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CODEX_HOME"

        def build_command(self, req: TurnRequest) -> TurnCommand:
            return TurnCommand(argv=[sys.executable, "-c", "print('ok')"], env={}, stdin_text=None)

        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(ok=True, text="final prose", summary="ok", session_id=sid, proof="absent")

        def probe_auth(self, account_home: str | None = None) -> AuthStatus:
            return AuthStatus("authenticated", "ok")

        def probe_quota(self, account_home: str | None = None) -> list:
            return []

    stub = _LateSessionStub()
    orig_spawn = runner_mod.spawn_contained
    orig_pin = runner_mod._pin_attempt_leases_indeterminate

    def _uncontained_spawn(*a, **k):
        cp = orig_spawn(*a, **k)
        cp.contained = False
        return cp

    sr = tmp_path / ".summon"
    race_checked: dict[str, object] = {}
    with open_store(sr) as st:
        st.upsert_account("a1", "codex", "default:codex", slots=2, auth="authenticated")
        tid = st.add_task({"title": "ro-race", "prompt": "p", "cwd": str(tmp_path), "cli": "codex"})
        t2 = st.add_task({"title": "rival-2conn", "prompt": "p", "cwd": str(tmp_path), "cli": "codex", "resume_ref": sid})
        st._conn.execute(
            "CREATE TRIGGER fail_lease BEFORE INSERT ON lease "
            "BEGIN SELECT RAISE(ABORT, 'lease boom'); END"
        )
        st._conn.commit()

        def _paused_pin(s_obj, task_id, attempt_id, reason):
            # Clear fault and probe from a SECOND connection BEFORE pin or attempt.end executes.
            with open_store(sr) as st2:
                st2._conn.execute("DROP TRIGGER IF EXISTS fail_lease")
                st2._conn.commit()
                dec, aid2, _ = admit_and_reserve(st2, t2, "sup:2", lease_resource=f"session:codex:{sid}")
                race_checked["action"] = dec.action
                race_checked["aid2"] = aid2
            return orig_pin(s_obj, task_id, attempt_id, reason)

        monkeypatch.setattr("summon_core.capacity.get_adapter", lambda _n: stub)
        monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: stub)
        monkeypatch.setattr(runner_mod, "spawn_contained", _uncontained_spawn)
        monkeypatch.setattr(runner_mod, "stop_tree", lambda *_a, **_k: False)
        monkeypatch.setattr(runner_mod, "_pin_attempt_leases_indeterminate", _paused_pin)

        res = execute_task(st, tid, sr, repo_cwd=tmp_path)
        assert res["state"] == "unknown"
        assert res.get("resume_ref") == sid
        assert race_checked == {"action": "hold", "aid2": None}


def test_redaction_1mb_linear_time_and_precision() -> None:
    import time
    from summon_core.digest import clean_dialogue_text

    mb = 1_000_000
    payloads = {
        "hex": "a1b2c3d4" * (mb // 8),
        "dots": "a." * (mb // 2),
        "id_dash": "id-" * (mb // 3),
        "b64url": "AbC0_xYz-" * (mb // 9),
        "b64url_kv": "AbC0_xYz-" * (mb // 9) + " key:val",
    }
    for name, body in payloads.items():
        t0 = time.monotonic()
        _ = redact_secrets(body)
        _ = clean_dialogue_text(body)
        dt = time.monotonic() - t0
        assert dt < 1.0, f"redaction too slow for {name}: {dt:.2f}s"

    # Quoted JSON, truncated PEM, and secret straddling clean_dialogue_text cutoff
    j_raw = '{"api_key": "supersecret12345", "nested": {"password": "my_json_password"}}'
    j_out = redact_secrets(j_raw)
    assert "supersecret12345" not in j_out and "my_json_password" not in j_out
    pem_trunc = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA0123456789abcdef\n"
    pem_out = redact_secrets(pem_trunc)
    assert "MIIEowIBAAKCAQEA" not in pem_out and "<redacted>" in pem_out
    cutoff_txt = ("x " * 7990) + "sk-ant-api03-abcdefghijklmnop1234567890 trailing"
    cut_out = clean_dialogue_text(cutoff_txt)
    assert "sk-ant-" not in cut_out and "abcdefghijklmnop" not in cut_out

    # Preserve ordinary prose and hyphenated identifiers
    for prose in (
        "This uses basic authentication for local requests.",
        "Keep the token budget small when polling status.",
        "See disk-usage-report for details.",
    ):
        assert redact_secrets(prose) == prose


def test_ordinary_dashboard_public_allowlist_and_dialogue_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sr = tmp_path / ".summon"
    with open_store(sr) as st:
        st.upsert_account("my-private-alias", "claude", "default:claude", slots=2, auth="authenticated")
        tid = st.add_task({"title": "public-title", "prompt": "p", "cwd": str(tmp_path), "cli": "claude"})
        st.record_task_session(
            tid,
            {"account": "my-private-alias", "session_id": "PRIVATE_SESSION_REF_123", "cli": "claude"},
            worktree="/secret/worktree/path",
        )
        st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, resume_ref) VALUES (?, 'my-private-alias', 1, 2, 'PRIVATE_SESSION_REF_123')",
            (tid,),
        )
        st._conn.execute(
            "INSERT INTO hold(kind, target, reason, active, created) VALUES ('cooldown', 'my-private-alias', 'PRIVATE_HOLD_REASON', 1, 1)"
        )
        st._conn.commit()
        monkeypatch.setenv("SUMMON_STORE_DIALOGUE", "0")
        assert st.append_dialogue(tid, "user", "SHOULD_NOT_STORE") is None
        st.upsert_attempt_dialogue(tid, 1, "SHOULD_NOT_STORE_EITHER")
        assert st.list_dialogue(tid) == []
    srv = build_server(sr, host="127.0.0.1", port=0, show_conversations=False)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status.json", timeout=3) as r:
            snap_txt = r.read().decode("utf-8")
        for needle in ("PRIVATE_SESSION_REF_123", "/secret/worktree/path", "my-private-alias", "PRIVATE_HOLD_REASON"):
            assert needle not in snap_txt
    finally:
        srv.shutdown()
        srv.server_close()


def test_expanded_secret_redaction_and_grouped_cap_and_posix_mode(tmp_path: Path) -> None:
    import os
    samples = {
        "sk-ant-api03-abcdefghijklmnop": "sk-ant-",
        "github_pat_11ABCDEF0123456789abcdefgh": "github_pat_",
        "xoxb-1234567890-abcdef123456": "xoxb-",
        "AIzaSyA1234567890abcdefghijk12345": "AIzaSyA",
        "ya29.a0AfH6SMBx1234567890abcdef": "ya29.a0Af",
        "AKIAIOSFODNN7EXAMPLE": "AKIAIOSF",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig1234567890ab": "eyJzdWIi",
        "Basic dXNlcjpzZWNyZXRwYXNz": "dXNlcjpzZWNy",
        "Bearer tok_abcdef1234567890": "tok_abcdef",
        "https://alice:hunter2pw@example.com/repo": "hunter2pw",
        "X-API-Key: my_custom_header_secret": "my_custom_header_secret",
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCY": "wJalrXUtnFEMI",
        "client_secret: \"my_oauth_secret_val\"": "my_oauth_secret_val",
    }
    for raw, needle in samples.items():
        assert needle not in redact_secrets(raw), f"failed to redact {raw!r}"

    sr = tmp_path / ".summon"
    with open_store(sr) as st:
        for g in range(12):
            for i in range(4):
                tid = st.add_task({"title": f"g{g}-{i}", "prompt": "p", "cwd": str(tmp_path)})
                st.set_task_state(tid, "failed", reason=f"err_{g}")
    res = dispatch_verb("status", {"cwd": str(tmp_path)}, state_root=sr)
    assert res["ok"] is True
    assert len(res["tasks"]) <= 25
    assert res.get("failure_groups")

    if os.name != "nt":
        from summon_core.store import ensure_private_dir, open_private_binary, write_private_bytes

        old_umask = os.umask(0o002)
        try:
            ps_root = tmp_path / "perm_store"
            with open_store(ps_root) as st_p:
                logs_d = ps_root / "logs"
                ensure_private_dir(logs_d)
                att_log = logs_d / "attempt-1.log"
                with open_private_binary(att_log) as fh:
                    fh.write(b"ok\n")
                gate_log = logs_d / "gate-1.log"
                write_private_bytes(gate_log, b"ok\n")
            assert (ps_root.stat().st_mode & 0o777) == 0o700
            assert (logs_d.stat().st_mode & 0o777) == 0o700
            assert ((ps_root / "summon.db").stat().st_mode & 0o777) == 0o600
            assert (att_log.stat().st_mode & 0o777) == 0o600
            assert (gate_log.stat().st_mode & 0o777) == 0o600
            # Existing permissive stores & logs get tightened on writable reopen
            os.chmod(ps_root, 0o755)
            os.chmod(logs_d, 0o755)
            os.chmod(ps_root / "summon.db", 0o644)
            os.chmod(att_log, 0o664)
            with open_store(ps_root):
                pass
            assert (ps_root.stat().st_mode & 0o777) == 0o700
            assert (logs_d.stat().st_mode & 0o777) == 0o700
            assert ((ps_root / "summon.db").stat().st_mode & 0o777) == 0o600
            assert (att_log.stat().st_mode & 0o777) == 0o600
        finally:
            os.umask(old_umask)
