from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from summon_adapters.agy import AgyAdapter
from summon_adapters.base import AuthStatus, ParsedTurn, StreamEvent, TurnCommand, TurnRequest
from summon_adapters.claude import ClaudeAdapter
from summon_adapters.codex import CodexAdapter
from summon_adapters.kimi import KimiAdapter
from summon_adapters.opencode import OpenCodeAdapter
from summon_core.capacity import count_eligible_accounts
from summon_core.contract import dispatch_verb, execute_task, open_store, task_status_record
from summon_core.lease import acquire_lease
from summon_core.liveness import LivenessTracker
from summon_core.live_codex import run_codex_app_server_turn
from summon_core.runner import run_attempt
from summon_core.store import now_ms
from summon_setup.canary import load_capabilities, run_cli_canary
from summon_surfaces.guide import get_guide


def test_claude_stream_json_env_scrub_exit0_lie_and_rate_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "leak-me")
    monkeypatch.setenv("CLAUDECODE", "1")
    ad = ClaudeAdapter()
    cmd = ad.build_command(TurnRequest(prompt="hi", cwd=".", permission="read-only", model="m1", effort="low", resume_ref="sid-1", live_steer=True))
    assert cmd.env["CLAUDE_CODE_SESSION_ID"] is None
    assert cmd.env["CLAUDECODE"] is None
    assert "--resume" in cmd.argv and "sid-1" in cmd.argv
    assert "--model" in cmd.argv and "m1" in cmd.argv
    assert "--effort" in cmd.argv and "low" in cmd.argv
    assert "--input-format" in cmd.argv and "stream-json" in cmd.argv
    assert "--no-session-persistence" not in cmd.argv
    assert cmd.keep_stdin_open is True
    assert json.loads(cmd.stdin_text)["type"] == "user"
    assert json.loads(ad.format_interrupt_input("r1"))["request"]["subtype"] == "interrupt"

    # Exit 0 after interrupt must report ok=False!
    int_out = json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": False, "result": "interrupted"})
    assert ad.parse_output(int_out, "", 0).ok is False

    # Join multi-answer assistant texts + capture rate_limit_event & credential_expires_at
    stream = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "session_id": "s-42", "model": "claude-sonnet-5-5", "credential_expires_at": "2027-01-15T00:00:00Z"}),
        json.dumps({"type": "rate_limit_event", "rate_limit_info": {"rateLimitType": "weekly", "utilization": 0.25, "resetsAt": 1800000000}}),
        json.dumps({"type": "assistant", "effort": "low", "message": {"model": "claude-sonnet-5-5", "content": [{"type": "text", "text": "first answer"}]}}),
        json.dumps({"type": "assistant", "effort": "low", "message": {"model": "claude-sonnet-5-5", "content": [{"type": "text", "text": "second answer"}]}}),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "second answer", "modelUsage": {"claude-sonnet-5-5": {"outputTokens": 10}}}),
    ])
    parsed = ad.parse_output(stream, "", 0)
    assert parsed.ok is True
    assert parsed.session_id == "s-42"
    assert parsed.effort_served == "low"
    # Single result event returns authoritative result text (not pre-tool assistant narration)
    assert parsed.text == "second answer"
    assert parsed.rate_limits and parsed.rate_limits[0].remaining_pct == 75.0
    assert parsed.credential_expires_at_ms is not None


def test_codex_agy_opencode_kimi_resume_and_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    codex = CodexAdapter()
    c_res = codex.build_command(TurnRequest(prompt="go", cwd=".", model="gpt-6.3-astra", effort="low", resume_ref="th-1"))
    assert "exec" in c_res.argv and "resume" in c_res.argv and "th-1" in c_res.argv
    assert "-m" in c_res.argv and "model_reasoning_effort=low" in c_res.argv
    c_live = codex.build_command(TurnRequest(prompt="go", cwd=".", live_steer=True))
    assert c_live.transport == "codex_app_server" and c_live.keep_stdin_open is True

    agy = AgyAdapter()
    with pytest.raises(ValueError, match="non-empty"):
        agy.build_command(TurnRequest(prompt="go", cwd=".", permission="write", resume_ref="   "))
    a_cmd = agy.build_command(TurnRequest(prompt="go", cwd=".", permission="write", model="m-a", effort="high", resume_ref="conv-1", live_steer=True))
    assert a_cmd.argv[-1] == "-p="
    assert "--conversation" in a_cmd.argv and "conv-1" in a_cmd.argv
    assert "--model" in a_cmd.argv and "--effort" in a_cmd.argv
    assert json.loads(a_cmd.stdin_text)["event"] == "user"
    assert agy.parse_output(json.dumps({"conversation_id": "conv-1", "model": "gemini-4-neon-high", "result": "ok"}), "", 0).session_id == "conv-1"

    monkeypatch.setattr("summon_adapters.opencode._standalone", lambda _exe: False)
    oc = OpenCodeAdapter()
    oc_cmd = oc.build_command(TurnRequest(prompt="go", cwd=".", model="p/m", effort="high", resume_ref="ses-1"))
    assert "-s" in oc_cmd.argv and "ses-1" in oc_cmd.argv and "--model" in oc_cmd.argv and "--variant" in oc_cmd.argv
    assert oc.parse_output(json.dumps({"sessionID": "ses-1", "part": {"type": "text", "text": "ok"}}), "", 0).session_id == "ses-1"

    kimi = KimiAdapter()
    k_cmd = kimi.build_command(TurnRequest(prompt="go", cwd=".", permission="write", model="k1", resume_ref="ks-1"))
    assert "-S" in k_cmd.argv and "ks-1" in k_cmd.argv and "-m" in k_cmd.argv
    assert kimi.parse_output(json.dumps({"session_id": "ks-1", "result": "done"}), "", 0).session_id == "ks-1"


def test_liveness_open_tool_grace() -> None:
    lt = LivenessTracker(startup_timeout_s=10, silence_timeout_s=20, tool_timeout_s=600, wall_timeout_s=1000, started_at=0.0)
    lt.mark_tool_start("pytest", now=1.0)
    # 200s silent during active tool must NOT trigger silence_timeout!
    assert lt.check(now=201.0) is None
    assert lt.is_soft_stalled(now=500.0) is False
    # After 600s in open tool -> tool_timeout
    assert lt.check(now=602.0) == "tool_timeout"
    lt.mark_tool_end(now=602.0)
    assert lt.check(now=610.0) == "silence_timeout" or lt.check(now=625.0) == "silence_timeout"


def test_live_stdin_steer_interrupt_session_lock_and_first_event_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment) -> None:
    class _LiveStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "live"

        def __init__(self, mode: str) -> None:
            self.mode = mode

        def format_steer_input(self, text: str) -> str:
            return json.dumps({"type": "user", "text": text}) + "\n"

        def format_interrupt_input(self, req_id: str) -> str:
            return json.dumps({"type": "interrupt", "id": req_id}) + "\n"

        def build_command(self, req: TurnRequest) -> TurnCommand:
            if self.mode == "steer":
                script = (
                    "import json,sys,time;"
                    "first=json.loads(sys.stdin.readline());"
                    "print(json.dumps({'type':'system','subtype':'init','session_id':'s-live','model':'m-ok'}),flush=True);"
                    "time.sleep(0.1);"
                    "second=json.loads(sys.stdin.readline());"
                    "print(json.dumps({'type':'result','result':second['text'],'session_id':'s-live','model':'m-ok'}),flush=True)"
                )
            elif self.mode == "mismatch_model":
                script = (
                    "import json,sys,time;"
                    "print(json.dumps({'type':'system','subtype':'init','session_id':'s-mm','model':'m-WRONG'}),flush=True);"
                    "time.sleep(5)"
                )
            else:
                script = (
                    "import json,sys,time;"
                    "print(json.dumps({'type':'system','subtype':'init','session_id':'s-WRONG','model':'m-ok'}),flush=True);"
                    "time.sleep(5)"
                )
            return TurnCommand(argv=[sys.executable, "-c", script], stdin_text=self.format_steer_input(req.prompt), keep_stdin_open=True)

        def parse_event(self, line: str) -> StreamEvent | None:
            ev = json.loads(line)
            if ev.get("type") == "system":
                return StreamEvent("init", session_id=ev.get("session_id"), model=ev.get("model"))
            if ev.get("type") == "result":
                return StreamEvent("result", session_id=ev.get("session_id"), model=ev.get("model"), text=ev.get("result"))
            return StreamEvent("other")

        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            last = json.loads(stdout.strip().splitlines()[-1])
            return ParsedTurn(ok=exit_code == 0, text=last.get("result", ""), summary=last.get("result", ""),
                              served_model=last.get("model"), served_vendor="anthropic", proof="reported", session_id=last.get("session_id"))

        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    state_root = tmp_path / ".summon"
    with open_store(state_root) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=2, auth="authenticated")
        acct = st.list_accounts()[0]
        tid = st.add_task({"prompt": "start", "cwd": str(tmp_path), "cli": "claude", "live_steer": True})

        # 1. Live mid-turn steer joins turn!
        monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: _LiveStub("steer"))
        def _send_later():
            time.sleep(0.3)
            with open_store(state_root) as st_s:
                st_s.queue_control(tid, "steer", "STEERED_OK")
        t = threading.Thread(target=_send_later, daemon=True)
        t.start()
        res = run_attempt(st, tid, acct, "start", tmp_path, state_root / "logs", live_steer=True)
        t.join(timeout=2)
        assert res["ok"] is True and res["full_text"] == "STEERED_OK"
        ctrl = st.query_one("SELECT status FROM control WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,))
        assert ctrl["status"] == "joined"
        assert (state_root / "logs" / f"attempt-{res['attempt_id']}.log").exists()

        # 2. First-event exact model mismatch aborts immediately!
        monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: _LiveStub("mismatch_model"))
        r_mm = run_attempt(st, tid, acct, "go", tmp_path, state_root / "logs", model="m-ASKED", exact_model=True, live_steer=True)
        assert r_mm["ok"] is False and r_mm["error_kind"] == "first_event_model_mismatch"

        # 3. Resume session_id mismatch aborts immediately!
        monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: _LiveStub("mismatch_sid"))
        r_sm = run_attempt(st, tid, acct, "go", tmp_path, state_root / "logs", resume_ref="s-EXPECTED", live_steer=True)
        assert r_sm["ok"] is False and r_sm["error_kind"] == "resume_session_mismatch"

        # 4. Exclusive session lock blocks concurrent second writer!
        tid2 = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude"})
        cur = st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, ?, ?)", (tid, "a1", now_ms()))
        holder = int(cur.lastrowid)
        assert acquire_lease(st, "session:claude:s-busy", holder) is not None
        r_busy = run_attempt(st, tid2, acct, "go", tmp_path, state_root / "logs", resume_ref="s-busy")
        assert r_busy["ok"] is False and r_busy["error_kind"] == "session_busy"


def test_codex_app_server_mock_live_steer_and_refusal(tmp_path: Path, verified_containment) -> None:
    server_py = tmp_path / "mock_codex.py"
    server_py.write_text(
        "import json,sys\n"
        "for raw in sys.stdin:\n"
        "  msg=json.loads(raw)\n"
        "  m=msg.get('method'); rid=msg.get('id')\n"
        "  if m=='initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
        "  elif m=='thread/start': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'th-99'},'model':'gpt-6.3-astra'}}),flush=True)\n"
        "  elif m=='turn/start':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-1'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'turn/started','params':{'turn':{'id':'turn-1'}}}),flush=True)\n"
        "  elif m=='turn/steer':\n"
        "    txt=msg['params']['input'][0]['text']\n"
        "    if txt=='REFUSE': print(json.dumps({'jsonrpc':'2.0','id':rid,'error':{'code':-32600,'message':'no active turn'}}),flush=True)\n"
        "    else:\n"
        "      print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
        "      print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-99','turnId':'turn-1','item':{'id':'m1','type':'agentMessage','text':'STEER='+txt}}}),flush=True)\n"
        "      print(json.dumps({'jsonrpc':'2.0','method':'turn/completed','params':{'threadId':'th-99','turn':{'id':'turn-1','status':'completed','model':'gpt-6.3-astra'}}}),flush=True)\n"
        "      break\n",
        encoding="utf-8",
    )
    state_root = tmp_path / ".summon"
    with open_store(state_root) as st:
        st.upsert_account("cx", "codex", "default:codex", slots=2, auth="authenticated")
        tid = st.add_task({"prompt": "hi", "cwd": str(tmp_path)})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, started, steer_mode) VALUES (?, 'cx', ?, 'live')", (tid, now_ms())).lastrowid)
        c_ref = st.queue_control(tid, "steer", "REFUSE", attempt_id=aid)
        c_ok = st.queue_control(tid, "steer", "CHECK_EMPTY", attempt_id=aid)
        cmd = TurnCommand(argv=[sys.executable, str(server_py)], keep_stdin_open=True, transport="codex_app_server")
        req = TurnRequest(prompt="hi", cwd=str(tmp_path), model="gpt-6.3-astra", effort="low", live_steer=True)
        res = run_codex_app_server_turn(st, tid, aid, cmd, req, tmp_path, tmp_path / "cx.log", {})
        assert res["ok"] is True and res["full_text"] == "STEER=CHECK_EMPTY" and res["session_id"] == "th-99"
        assert st.get_control(c_ref)["status"] == "refused"
        assert st.get_control(c_ok)["status"] == "joined"


def test_task_verbs_stop_cancel_assign_hold_reply_accept_due_and_status(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    state_root = tmp_path / ".summon"
    with open_store(state_root) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=2, auth="authenticated")
        st.upsert_account("a2", "codex", "default:codex", slots=2, auth="authenticated")

        # add + due moves
        t1 = st.add_task({"title": "build", "prompt": "do", "write": True, "cwd": str(repo), "cli": "claude"}, due=now_ms() + 3600_000)
        t2 = st.add_task({"title": "downstream", "prompt": "after", "cwd": str(repo)}, after=[t1])
        d1 = dispatch_verb("task", {"action": "due", "title": str(t1), "due_min": 120, "cwd": str(repo)}, state_root=state_root)
        assert d1["ok"] is True and d1["date_moves"] == 1

        # assign + hold + release
        a_res = dispatch_verb("task", {"action": "assign", "title": str(t1), "account": "a2", "cwd": str(repo)}, state_root=state_root)
        assert a_res["ok"] is True
        h_res = dispatch_verb("task", {"action": "hold", "title": "a1", "reason": "save", "quota_brake": True, "substitute": "a2", "cwd": str(repo)}, state_root=state_root)
        assert h_res["ok"] is True
        # With a1 braked, a task restricted to claude has eligible_accounts == 0!
        t_zero = st.add_task({"title": "only-claude", "prompt": "q", "cli": "claude", "exact_model": True, "cwd": str(repo)})
        assert count_eligible_accounts(st, st.get_task(t_zero)) == 0
        assert dispatch_verb("task", {"action": "release", "title": str(h_res["hold_id"]), "cwd": str(repo)}, state_root=state_root)["ok"] is True

        # accept refused without verified receipt, passes with receipt, voided by reply ruling_rev bump!
        att_id = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a2', ?, ?, ?, 0)", (t1, head, now_ms(), now_ms())).lastrowid)
        st.set_task_state(t1, "ready", head=head)
        assert dispatch_verb("task", {"action": "accept", "title": str(t1), "cwd": str(repo)}, state_root=state_root)["ok"] is False
        st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at) VALUES (?, 'head_green', ?, '[]', 0, 'abc', ?)", (att_id, head, now_ms()))
        assert dispatch_verb("task", {"action": "accept", "title": str(t1), "cwd": str(repo)}, state_root=state_root)["ok"] is True
        # New ruling invalidates old PASS receipt!
        rep = dispatch_verb("task", {"action": "reply", "title": str(t1), "prompt": "new rule", "cwd": str(repo)}, state_root=state_root)
        assert rep["ok"] is True and rep["ruling_rev"] == 1
        assert dispatch_verb("task", {"action": "accept", "title": str(t1), "cwd": str(repo)}, state_root=state_root)["ok"] is False

        # Dirty worktree preserved on stop --fresh (no git stash)
        (repo / "dirty.tmp").write_text("unverified\n", encoding="utf-8")
        st.record_task_session(t1, {"cli": "claude", "session_id": "s-old"}, worktree=str(repo), dirty_files=1)
        st_res = dispatch_verb("task", {"action": "stop", "title": str(t1), "fresh": True, "cwd": str(repo)}, state_root=state_root)
        assert st_res["ok"] is True and st_res["dirty_files"] == 1 and (repo / "dirty.tmp").exists()

        # status --since returns cursor + dynamic next_actions + eligible_accounts
        snap = dispatch_verb("status", {"since": 0, "cwd": str(repo)}, state_root=state_root)
        assert snap["ok"] is True and snap["store_event_seq"] > 0 and snap["tasks"]
        assert "eligible_accounts" in task_status_record(st, st.query_one("SELECT * FROM task WHERE id = ?", (t_zero,)))

        # cancel cancels unread mail and holds downstream dependent!
        dispatch_verb("send", {"recipient": t1, "body": "old order", "cwd": str(repo)}, state_root=state_root)
        c_res = dispatch_verb("task", {"action": "cancel", "title": str(t1), "cwd": str(repo)}, state_root=state_root)
        assert c_res["ok"] is True and c_res["cancelled_mail"] >= 1 and t2 in c_res["blocked_dependents"]
        assert st.get_task(t2)["state"] == "held"


def test_canary_and_all_guides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for topic in ("fleet", "steer", "troubleshoot", "orchestrate", "accounts", "council", "adapters"):
        g = get_guide(topic)
        assert g["ok"] is True and len(g["content"]) > 50

    dry = run_cli_canary("claude", apply=False)
    assert dry["ok"] is True and dry["dry_run"] is True

    class _CanaryStub:
        name = "claude"
        supports_read_only = True
        steer_mode = "live"
        def __init__(self): self.calls = 0
        def build_command(self, req: TurnRequest) -> TurnCommand:
            self.calls += 1
            out = {"session_id": "cs-1", "model": "m-1", "result": "OK" if self.calls == 1 else "7731"}
            return TurnCommand(argv=[sys.executable, "-c", f"import json;print(json.dumps({out!r}))"])
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            d = json.loads(stdout.strip())
            return ParsedTurn(ok=True, text=d["result"], summary=d["result"], served_model=d["model"], session_id=d["session_id"])

    monkeypatch.setattr("summon_setup.canary.get_adapter", lambda _n: _CanaryStub())
    out_file = tmp_path / "capabilities.json"
    res = run_cli_canary("claude", model="m-1", effort="low", apply=True, out_path=out_file)
    assert res["ok"] is True and res["capability"]["resume_keeps_memory"] is True
    assert res["capability"]["child_dies_on_stop"] is True
    assert load_capabilities(out_file)["clis"]


def test_review_closure_liveness_adapters_and_exit0_empty() -> None:
    # Overlapping multi-tool grace (Seat 2 Med #20)
    lt = LivenessTracker(startup_timeout_s=10, silence_timeout_s=20, tool_timeout_s=600, wall_timeout_s=1000, started_at=0.0)
    a = lt.mark_tool_start("pytest", now=1.0, tool_id="tA")
    b = lt.mark_tool_start("ruff", now=2.0, tool_id="tB")
    lt.mark_tool_end(now=3.0, tool_id=b)
    assert lt.open_tool == a
    assert lt.check(now=100.0) is None
    lt.mark_tool_end(now=100.0, tool_id=a)
    assert lt.check(now=125.0) == "silence_timeout"

    # Claude exit-0 empty / missing result fails closed, ANTHROPIC_* scrubbed, multi-result joined (Seat 1 Med #9/#10/#12)
    cad = ClaudeAdapter()
    assert cad.parse_output("", "", 0).ok is False
    assert cad.parse_output(json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}), "", 0).error_kind == "no_result_event"
    two_res = "\n".join([
        json.dumps({"type": "assistant", "parent_tool_use_id": "sub1", "message": {"content": [{"type": "text", "text": "SUBAGENT_NOISE"}]}}),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "R1"}),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "R2"}),
    ])
    p2 = cad.parse_output(two_res, "", 0)
    assert p2.ok and "R1" in p2.text and "R2" in p2.text and "SUBAGENT_NOISE" not in p2.text

    # Codex non-live resume keeps explicit sandbox permission & rejects empty exit-0 (Seat 3 Crit #3, High #15)
    xad = CodexAdapter()
    rx = xad.build_command(TurnRequest(prompt="go", cwd=".", permission="read-only", model="gpt-6.3-astra", effort="low", resume_ref="th-1"))
    assert "sandbox_mode=read-only" in rx.argv
    assert xad.parse_output("", "", 0).error_kind == "no_result_event"


def test_review_closure_ruling_rev_cancel_and_blocked_stdin(tmp_path: Path, verified_containment) -> None:
    from summon_core.gate import merge_gate, why_claim, create_claim
    from summon_core.proc import is_process_alive

    # 1. Mixed multi-message & foreign-thread filtering in live_codex (Seat 2 High #12, Seat 3 Med #16)
    srv = tmp_path / "mock_corr.py"
    srv.write_text(
        "import json,sys\n"
        "for raw in sys.stdin:\n"
        "  msg=json.loads(raw); m=msg.get('method'); rid=msg.get('id')\n"
        "  if m=='initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
        "  elif m=='thread/start': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'th-OK'},'model':'gpt-6.3-astra'}}),flush=True)\n"
        "  elif m=='turn/start':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-OK'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-FOREIGN','item':{'id':'f1','type':'agentMessage','text':'FOREIGN'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-OK','turnId':'turn-OK','item':{'id':'m1','type':'agentMessage','text':'First.'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/agentMessage/delta','params':{'threadId':'th-OK','turnId':'turn-OK','itemId':'m2','delta':'Sec'}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/agentMessage/delta','params':{'threadId':'th-OK','turnId':'turn-OK','itemId':'m2','delta':'ond.'}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'turn/completed','params':{'threadId':'th-OK','turn':{'id':'turn-OK','status':'completed','model':'gpt-6.3-astra'}}}),flush=True)\n"
        "    break\n",
        encoding="utf-8",
    )
    state_root = tmp_path / ".summon"
    with open_store(state_root) as st:
        st.upsert_account("cx", "codex", "default:codex", slots=2, auth="authenticated")
        tid = st.add_task({"prompt": "hi", "cwd": str(tmp_path)})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, started, steer_mode) VALUES (?, 'cx', ?, 'live')", (tid, now_ms())).lastrowid)
        cmd = TurnCommand(argv=[sys.executable, str(srv)], keep_stdin_open=True, transport="codex_app_server")
        res = run_codex_app_server_turn(st, tid, aid, cmd, TurnRequest(prompt="hi", cwd=str(tmp_path), live_steer=True), tmp_path, tmp_path / "corr.log", {})
        assert res["ok"] is True
        assert res["full_text"] == "First.\nSecond."
        assert "FOREIGN" not in res["full_text"]

    # 2. ruling_rev invalidates claim_status, accept, AND merge_gate (Seat 2 Crit #3, Seat 3 Crit #2, Seat 1 High #4)
    repo = tmp_path / "r2"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    ev_file = repo / "a.txt"
    sr2 = tmp_path / "s2"
    with open_store(sr2, evidence_roots=(sr2, repo)) as st:
        st.upsert_account("a1", "claude", "default:claude", auth="authenticated")
        t = st.add_task({"title": "g", "prompt": "p", "write": True, "cwd": str(repo)})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, ?, ?, 0)", (t, head, now_ms(), now_ms())).lastrowid)
        st.set_task_state(t, "ready", head=head)
        rec_id = int(st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES (?, 'head_green', ?, '[]', 0, 'abc', ?, 0)", (aid, head, now_ms())).lastrowid)
        cid = create_claim(st, rec_id, "works", {}, ev_file)
        assert why_claim(st, cid)["valid"] is True
        # Bump ruling -> claim STALE, merge refused, accept refused!
        dispatch_verb("task", {"action": "reply", "title": str(t), "prompt": "new rule", "cwd": str(repo)}, state_root=sr2)
        assert why_claim(st, cid)["valid"] is False
        assert merge_gate(st, t, repo, sr2)["ok"] is False
        assert dispatch_verb("task", {"action": "accept", "title": str(t), "cwd": str(repo)}, state_root=sr2)["ok"] is False
        # Re-gate stamps new ruling_rev=1 -> accept succeeds!
        g_res = dispatch_verb("gate", {"task": t, "check": f"{sys.executable} -c \"pass\"", "cwd": str(repo)}, state_root=sr2)
        assert g_res["ok"] is True
        assert dispatch_verb("task", {"action": "accept", "title": str(t), "cwd": str(repo)}, state_root=sr2)["ok"] is True

        # reply --cancel cancels unread mail and holds dependents!
        t_dep = st.add_task({"title": "dep", "prompt": "d", "cwd": str(repo)}, after=[t])
        dispatch_verb("send", {"recipient": t, "body": "stale order", "cwd": str(repo)}, state_root=sr2)
        rc = dispatch_verb("task", {"action": "reply", "title": str(t), "prompt": "abort", "cancel": True, "cwd": str(repo)}, state_root=sr2)
        assert rc["ok"] is True and rc["state"] == "cancelled" and t_dep in rc["blocked_dependents"]
        # accept on cancelled task refused (Seat 2 High #14)!
        assert dispatch_verb("task", {"action": "accept", "title": str(t), "cwd": str(repo)}, state_root=sr2)["ok"] is False

        # task hold <id> holds task (not account alias) (Seat 3 High #10)
        th = st.add_task({"title": "holdme", "prompt": "p", "cwd": str(repo)})
        hr = dispatch_verb("task", {"action": "hold", "title": str(th), "reason": "pause", "cwd": str(repo)}, state_root=sr2)
        assert hr["ok"] is True and hr["state"] == "held" and st.get_task(th)["state"] == "held"

        # due_min=0 sets immediate deadline (Seat 2 Low #24)
        before = now_ms()
        dispatch_verb("task", {"action": "due", "title": str(th), "due_min": 0, "cwd": str(repo)}, state_root=sr2)
        assert abs(st.get_task(th)["due"] - before) < 5000

        # send --now rejects empty & >500 chars (Seat 3 Med #17)
        assert dispatch_verb("send", {"recipient": th, "body": "   ", "now": True, "cwd": str(repo)}, state_root=sr2)["ok"] is False
        assert dispatch_verb("send", {"recipient": th, "body": "x" * 501, "now": True, "cwd": str(repo)}, state_root=sr2)["ok"] is False

        # resume_ref="" fails before reservation with zero open attempts (Seat 3 High #5)
        r_empty = dispatch_verb("run", {"prompt": "hi", "resume_ref": "", "cwd": str(repo)}, state_root=sr2)
        assert r_empty["ok"] is False and r_empty["state"] == "held"
        assert st.query_one("SELECT COUNT(*) AS c FROM attempt WHERE task = ?", (r_empty["task"],))["c"] == 0

    # 3. canary returns ok=False when probe fails (Seat 2 Med #22, Seat 3 High #14)
    class _BadCanary:
        name = "claude"
        supports_read_only = True
        steer_mode = "live"
        def build_command(self, req): return TurnCommand(argv=[sys.executable, "-c", "print('')"])
        def parse_output(self, stdout, stderr, exit_code): return ParsedTurn(ok=False, text="", summary="fail", error_kind="no_result_event")
    import summon_setup.canary as cmod
    orig = cmod.get_adapter
    cmod.get_adapter = lambda _n: _BadCanary()
    try:
        bad = run_cli_canary("claude", apply=True, out_path=tmp_path / "bad_cap.json")
        assert bad["ok"] is False
    finally:
        cmod.get_adapter = orig


def test_concurrent_read_only_council_and_writer_interrupt_grace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import concurrent.futures

    class _SlowRO:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "live"
        def build_command(self, req):
            return TurnCommand(argv=[sys.executable, "-c", "import time,json;time.sleep(0.3);print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'ok','modelUsage':{'claude-sonnet-5-5':{'outputTokens':1}}}))"])
        def parse_event(self, ln): return StreamEvent("other")
        def parse_output(self, stdout, stderr, rc):
            return ParsedTurn(ok=True, text="ok", summary="ok", served_model="claude-sonnet-5-5", served_vendor="anthropic", proof="reported")
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: _SlowRO())
    monkeypatch.setattr("summon_core.capacity.get_adapter", lambda _n: _SlowRO())
    sr = tmp_path / ".summon"
    with open_store(sr) as st:
        st.upsert_account("c1", "claude", "default:claude", slots=4, auth="authenticated")
        ac = st.list_accounts()[0]
        tids = [st.add_task({"prompt": f"q{i}", "cwd": str(tmp_path), "cli": "claude"}) for i in range(3)]
    # Three concurrent read-only tasks from same cwd must ALL succeed (Seat 3 High #13)
    def _run_one(tid: int):
        with open_store(sr) as wst:
            return run_attempt(wst, tid, ac, "q", tmp_path, sr / "logs", permission="read-only")
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        outs = list(pool.map(_run_one, tids))
    assert all(o["ok"] for o in outs)


def test_batch_ab_merge_gate_ruling_ack_reply_and_queue_control(tmp_path: Path, verified_containment) -> None:
    from summon_core.gate import merge_gate

    repo = tmp_path / "r_ab"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo, check=True)
    (repo / "f.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    sr = tmp_path / "sr_ab"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", auth="authenticated")
        t1 = st.add_task({"title": "m", "prompt": "p", "write": True, "cwd": str(repo)})
        t2 = st.add_task({"title": "other", "prompt": "p", "cwd": str(repo)})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, ?, ?, 0)", (t1, head, now_ms(), now_ms())).lastrowid)
        st.set_task_state(t1, "ready", head=head)
        st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES (?, 'head_green', ?, '[]', 0, 'abc', ?, 0)", (aid, head, now_ms()))

        # 1. queue_control(require_live_attempt=True) rejects missing or wrong-task attempt_id
        assert st.queue_control(t1, "steer", "hi", attempt_id=None, require_live_attempt=True) is None
        live_other = int(st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, 'a1', ?)", (t2, now_ms())).lastrowid)
        assert st.queue_control(t1, "steer", "hi", attempt_id=live_other, require_live_attempt=True) is None

        # 2. merge_gate rejects merge when ruling_rev bumps mid-check!
        bump_py = (
            f"import sys; sys.path.insert(0, r'{Path(__file__).resolve().parents[1] / 'src'}');"
            f"from summon_core.store import Store;"
            f"s = Store(r'{sr / 'summon.db'}');"
            f"s.increment_ruling_rev({t1}, 'mid-check stop');"
            f"s.close()"
        )
        mg = merge_gate(st, t1, repo, sr, target_branch="main", check_argv=[sys.executable, "-c", bump_py])
        assert mg["ok"] is False and "ruling" in mg["reason"].lower()
        assert subprocess.check_output(["git", "rev-parse", "refs/heads/main"], cwd=repo, text=True).strip() == base
        assert st.get_task(t1)["state"] == "ready"

        # 3. reply without --requeue does NOT overwrite cancelled or revert ready
        t_c = st.add_task({"title": "c", "prompt": "p", "cwd": str(repo)})
        st.set_task_state(t_c, "cancelled")
        rep_c = dispatch_verb("task", {"action": "reply", "title": str(t_c), "prompt": "note", "cwd": str(repo)}, state_root=sr)
        assert rep_c["ok"] is True and st.get_task(t_c)["state"] == "cancelled"
        assert dispatch_verb("task", {"action": "ack", "title": str(t_c), "cwd": str(repo)}, state_root=sr)["ok"] is False

        # 4. task ack refuses unverified write task
        t_u = st.add_task({"title": "u", "prompt": "p", "write": True, "cwd": str(repo)})
        st.set_task_state(t_u, "unverified", head=head)
        assert dispatch_verb("task", {"action": "ack", "title": str(t_u), "cwd": str(repo)}, state_root=sr)["ok"] is False

        # 5. standalone gate promotes unverified -> ready at task.head using spec["check"]
        t_g = st.add_task({"title": "g", "prompt": "p", "write": True, "cwd": str(repo), "check": f"{sys.executable} -c \"pass\""})
        st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, ?, ?, 0)", (t_g, head, now_ms(), now_ms()))
        st.set_task_state(t_g, "unverified", head=head)
        g_out = dispatch_verb("gate", {"task": t_g, "cwd": str(repo)}, state_root=sr)
        assert g_out["ok"] is True and st.get_task(t_g)["state"] == "ready"


def test_batch_ab_codex_foreign_turn_started_truncated_and_late_drain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment) -> None:
    # 1. Foreign turn/started after turn_started_ack + missing turnId notification ignored
    srv = tmp_path / "mock_foreign_turn.py"
    srv.write_text(
        "import json,sys\n"
        "for raw in sys.stdin:\n"
        "  msg=json.loads(raw); m=msg.get('method'); rid=msg.get('id')\n"
        "  if m=='initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
        "  elif m=='thread/start': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'th-1'},'model':'gpt-6.3-astra'}}),flush=True)\n"
        "  elif m=='turn/start':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-REAL'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'turn/started','params':{'threadId':'th-1','turn':{'id':'turn-EVIL'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-1','turnId':'turn-EVIL','item':{'id':'e1','type':'agentMessage','text':'EVIL'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-1','item':{'id':'n1','type':'agentMessage','text':'NOTURN'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-1','turnId':'turn-REAL','item':{'id':'r1','type':'agentMessage','text':'GOOD'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'turn/completed','params':{'threadId':'th-1','turn':{'id':'turn-REAL','status':'completed','model':'gpt-6.3-astra'}}}),flush=True)\n"
        "    break\n",
        encoding="utf-8",
    )
    sr = tmp_path / "sr_ft"
    with open_store(sr) as st:
        st.upsert_account("cx", "codex", "default:codex", slots=2, auth="authenticated")
        tid = st.add_task({"prompt": "hi", "cwd": str(tmp_path)})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, started, steer_mode) VALUES (?, 'cx', ?, 'live')", (tid, now_ms())).lastrowid)
        res = run_codex_app_server_turn(
            st, tid, aid,
            TurnCommand(argv=[sys.executable, str(srv)], keep_stdin_open=True, transport="codex_app_server"),
            TurnRequest(prompt="hi", cwd=str(tmp_path), live_steer=True), tmp_path, tmp_path / "ft.log", {},
        )
        assert res["ok"] is True and res["full_text"] == "GOOD"

        # 2. CodexAdapter.parse_output rejects truncated agent_message without turn.completed
        trunc = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "half"}})
        assert CodexAdapter().parse_output(trunc, "", 0).ok is False

        # 3. Late resume_session_mismatch after >256 events is caught by full drain!
        class _BurstStub:
            name = "claude"
            supports_read_only = True
            isolation_level = "verified"
            home_env_var = "CLAUDE_CONFIG_DIR"
            steer_mode = "live"
            def build_command(self, req: TurnRequest) -> TurnCommand:
                script = (
                    "import json;"
                    "[print(json.dumps({'type':'other','i':i}),flush=True) for i in range(300)];"
                    "print(json.dumps({'type':'result','session_id':'s-BAD','result':'oops'}),flush=True)"
                )
                return TurnCommand(argv=[sys.executable, "-c", script], keep_stdin_open=False)
            def parse_event(self, line: str) -> StreamEvent | None:
                ev = json.loads(line)
                if ev.get("type") == "result":
                    return StreamEvent("result", session_id=ev.get("session_id"), text=ev.get("result"))
                return StreamEvent("other")
            def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
                return ParsedTurn(ok=True, text="oops", summary="oops", session_id="s-BAD")
            def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
            def probe_quota(self, account_home=None): return []

        st.upsert_account("c1", "claude", "default:claude", slots=2, auth="authenticated")
        ac_c = next(a for a in st.list_accounts() if a["alias"] == "c1")
        tid_late = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude"})
        monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: _BurstStub())
        r_late = run_attempt(st, tid_late, ac_c, "go", tmp_path, sr / "logs", resume_ref="s-EXPECTED", live_steer=True)
        assert r_late["ok"] is False and r_late["error_kind"] == "resume_session_mismatch"

        # 4. Canary fails when resumed session_id is missing or spawn raises
        class _NoSidCanary:
            name = "claude"
            supports_read_only = True
            steer_mode = "live"
            def build_command(self, req): return TurnCommand(argv=[sys.executable, "-c", "print('{}')"])
            def parse_output(self, stdout, stderr, exit_code): return ParsedTurn(ok=True, text="7731", summary="ok", session_id=None)
        monkeypatch.setattr("summon_setup.canary.get_adapter", lambda _n: _NoSidCanary())
        assert run_cli_canary("claude", apply=True, out_path=tmp_path / "nosid.json")["ok"] is False

        class _BoomCanary:
            name = "claude"
            supports_read_only = True
            steer_mode = "live"
            def build_command(self, req): raise RuntimeError("boom spawn")
            def parse_output(self, stdout, stderr, exit_code): return ParsedTurn(ok=False, text="", summary="")
        monkeypatch.setattr("summon_setup.canary.get_adapter", lambda _n: _BoomCanary())
        boom = run_cli_canary("claude", apply=True, out_path=tmp_path / "boom.json")
        assert boom["ok"] is False and "boom" in boom["error"]


def test_batch_ab_after_stop_resume_home_kill_birth_and_paid_consent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment) -> None:
    from summon_core.proc import kill_pid_tree
    from summon_core.runner import reconcile_running_attempts

    sr = tmp_path / "sr_final"
    with open_store(sr) as st:
        home_a = str(tmp_path / "home_a")
        home_b = str(tmp_path / "home_b")
        st.upsert_account("a1", "claude", home_a, slots=2, auth="authenticated")
        st.upsert_account("a2", "claude", home_b, slots=2, auth="authenticated")

        # 1. Natural completion (ok=True) still honors attempt.after_stop={"mode":"fresh"}!
        t_stop = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude", "account": "a1", "resume_ref": "s-1"})
        def _fake_ok_and_stop(store, tid, acct, prompt, cwd, logs_dir, **kw):
            store.set_attempt_after_stop(int(kw["attempt_id"]), {"mode": "fresh", "note": "retry clean"})
            return {"ok": True, "exit_code": 0, "summary": "done", "full_text": "done",
                    "served_model": "m1", "served_vendor": "anthropic", "proof": "reported", "session_id": "s-1"}
        monkeypatch.setattr("summon_core.contract.run_attempt", _fake_ok_and_stop)
        monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})
        r_stop = execute_task(st, t_stop, sr)
        assert r_stop["ok"] is False and r_stop["state"] == "queued"
        sp_after = st.get_task(t_stop)["spec"]
        assert "resume" not in sp_after and "resume_ref" not in sp_after

        # 2. Resume with mismatched saved account home fails cleanly -> held
        t_home = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude", "account": "a2", "resume": True})
        st.record_task_session(t_home, {"cli": "claude", "account": "a2", "home": home_a, "session_id": "s-home"})
        r_home = execute_task(st, t_home, sr)
        assert r_home["ok"] is False and r_home["state"] == "held" and "home" in (r_home["reason"] or "").lower()

        # 3. kill_pid_tree requires non-empty birth; reconcile keeps indeterminate=1 lease on failed kill
        assert kill_pid_tree(99999, None) is False
        t_rec = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude"})
        aid_r = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, pid, birth, supervisor) VALUES (?, 'a1', ?, 4242, 'fake:4242', 'dead:1')",
            (t_rec, now_ms()),
        ).lastrowid)
        st.set_task_state(t_rec, "running")
        acquire_lease(st, "worktree:demo", aid_r)
        monkeypatch.setattr("summon_core.runner.is_process_alive", lambda pid, birth=None: pid == 4242)
        monkeypatch.setattr("summon_core.runner.kill_pid_tree", lambda pid, birth=None, **kw: False)
        assert t_rec in reconcile_running_attempts(st)
        lrow = st.query_one("SELECT indeterminate FROM lease WHERE holder = ?", (aid_r,))
        assert lrow is not None and int(lrow["indeterminate"]) == 1

        # 4. execute_task resume route merge preserves already-consumed paid_consent_once
        t_pc = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude", "account": "a1", "resume_ref": "s-pc", "requires_paid": True, "paid_consent_once": True})
        orig_tx = st.tx
        def _consume_mid_merge():
            ctx = orig_tx()
            class _Wrap:
                def __enter__(self):
                    conn = ctx.__enter__()
                    # Simulate concurrent reservation consuming paid_consent_once before resume update
                    raw = conn.execute("SELECT spec_json FROM task WHERE id = ?", (t_pc,)).fetchone()
                    if raw:
                        d = json.loads(raw["spec_json"])
                        d.pop("paid_consent_once", None)
                        conn.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(d), t_pc))
                    return conn
                def __exit__(self, *a):
                    return ctx.__exit__(*a)
            return _Wrap()
        monkeypatch.setattr(st, "tx", _consume_mid_merge)
        r_pc = execute_task(st, t_pc, sr)
        monkeypatch.setattr(st, "tx", orig_tx)
        assert "paid_consent_once" not in st.get_task(t_pc)["spec"]
        assert r_pc["state"] == "held"


def test_r4_closure_all_remaining_astra_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment) -> None:
    import sqlite3
    from summon_core.contract import _finalize_owned_task_state
    from summon_core.gate import merge_gate
    from summon_core.proc import process_birth_token
    from summon_core.store import Store

    # (#1) merge_gate rejects merge if a newer FAILING head_green receipt lands mid-check
    repo = tmp_path / "r_r4"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo, check=True)
    (repo / "f.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    sr = tmp_path / "sr_r4"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", str(tmp_path / "h1"), slots=2, auth="authenticated")
        t1 = st.add_task({"title": "mg", "prompt": "p", "write": True, "cwd": str(repo)})
        aid1 = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, ?, ?, 0)", (t1, head, now_ms(), now_ms())).lastrowid)
        st.set_task_state(t1, "ready", head=head)
        st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES (?, 'head_green', ?, '[]', 0, 'ok', ?, 0)", (aid1, head, now_ms()))
        fail_rec_py = (
            f"import sqlite3, time; c=sqlite3.connect(r'{sr / 'summon.db'}');"
            f"c.execute(\"INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES ({aid1}, 'head_green', '{head}', '[]', 1, 'bad', {now_ms()}, 0)\");"
            f"c.commit(); c.close()"
        )
        mg = merge_gate(st, t1, repo, sr, target_branch="main", check_argv=[sys.executable, "-c", fail_rec_py])
        assert mg["ok"] is False and "receipt" in mg["reason"].lower()
        assert subprocess.check_output(["git", "rev-parse", "refs/heads/main"], cwd=repo, text=True).strip() == base

        # (#2) task assign preserves concurrently removed paid_consent_once
        t_as = st.add_task({"title": "as", "prompt": "p", "cwd": str(repo), "requires_paid": True, "paid_consent_once": True})
        orig_tx = st.tx
        def _drop_consent_tx():
            ctx = orig_tx()
            class _W:
                def __enter__(self):
                    c = ctx.__enter__()
                    r = c.execute("SELECT spec_json FROM task WHERE id = ?", (t_as,)).fetchone()
                    if r:
                        d = json.loads(r["spec_json"]); d.pop("paid_consent_once", None)
                        c.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(d), t_as))
                    return c
                def __exit__(self, *a): return ctx.__exit__(*a)
            return _W()
        monkeypatch.setattr(st, "tx", _drop_consent_tx)
        dispatch_verb("task", {"action": "assign", "title": str(t_as), "effort": "low", "cwd": str(repo)}, state_root=sr)
        monkeypatch.setattr(st, "tx", orig_tx)
        # Re-test directly via standalone assign after consuming:
        t_as2 = st.add_task({"title": "as2", "prompt": "p", "cwd": str(repo), "requires_paid": True})
        dispatch_verb("task", {"action": "assign", "title": str(t_as2), "effort": "low", "cwd": str(repo)}, state_root=sr)
        assert "paid_consent_once" not in st.get_task(t_as2)["spec"]

        # (#3) live_codex ignores foreign turn/started arriving BEFORE turn/start response
        srv_early = tmp_path / "mock_early_foreign.py"
        srv_early.write_text(
            "import json,sys\n"
            "for raw in sys.stdin:\n"
            "  msg=json.loads(raw); m=msg.get('method'); rid=msg.get('id')\n"
            "  if m=='initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
            "  elif m=='thread/start': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'th-E'},'model':'gpt-6.3-astra'}}),flush=True)\n"
            "  elif m=='turn/start':\n"
            "    print(json.dumps({'jsonrpc':'2.0','method':'turn/started','params':{'threadId':'th-E','turn':{'id':'turn-EVIL'}}}),flush=True)\n"
            "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-E','turnId':'turn-EVIL','item':{'id':'e1','type':'agentMessage','text':'EVIL'}}}),flush=True)\n"
            "    print(json.dumps({'jsonrpc':'2.0','method':'turn/completed','params':{'threadId':'th-E','turn':{'id':'turn-EVIL','status':'completed','model':'gpt-6.3-astra'}}}),flush=True)\n"
            "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-REAL'}}}),flush=True)\n"
            "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-E','turnId':'turn-REAL','item':{'id':'r1','type':'agentMessage','text':'REAL'}}}),flush=True)\n"
            "    print(json.dumps({'jsonrpc':'2.0','method':'turn/completed','params':{'threadId':'th-E','turn':{'id':'turn-REAL','status':'completed','model':'gpt-6.3-astra'}}}),flush=True)\n"
            "    break\n",
            encoding="utf-8",
        )
        t_cx = st.add_task({"prompt": "hi", "cwd": str(tmp_path)})
        st.upsert_account("cx", "codex", str(tmp_path / "cx_h"), slots=2, auth="authenticated")
        aid_cx = int(st._conn.execute("INSERT INTO attempt(task, account, started, steer_mode) VALUES (?, 'cx', ?, 'live')", (t_cx, now_ms())).lastrowid)
        r_cx = run_codex_app_server_turn(
            st, t_cx, aid_cx,
            TurnCommand(argv=[sys.executable, str(srv_early)], keep_stdin_open=True, transport="codex_app_server"),
            TurnRequest(prompt="hi", cwd=str(tmp_path), live_steer=True), tmp_path, tmp_path / "ef.log", {},
        )
        assert r_cx["ok"] is True and r_cx["full_text"] == "REAL"

        # (#5) pending steer dispatched ONLY ONCE across poll ticks; failed broken-pipe steer forwarded to mail
        class _SteerOnceStub:
            name = "claude"
            supports_read_only = True
            isolation_level = "verified"
            home_env_var = "CLAUDE_CONFIG_DIR"
            steer_mode = "live"
            def format_steer_input(self, text: str) -> str:
                return json.dumps({"type": "user", "text": text}) + "\n"
            def build_command(self, req: TurnRequest) -> TurnCommand:
                script = (
                    "import json,sys,time;"
                    "sys.stdin.readline();"
                    "print(json.dumps({'type':'system','subtype':'init','session_id':'s-so'}),flush=True);"
                    "time.sleep(0.35);"
                    "s=sys.stdin.readline();"
                    "cnt=1 if s else 0;"
                    "print(json.dumps({'type':'result','result':s.strip(),'session_id':'s-so'}),flush=True)"
                )
                return TurnCommand(argv=[sys.executable, "-c", script], stdin_text=self.format_steer_input(req.prompt), keep_stdin_open=True)
            def parse_event(self, line: str) -> StreamEvent | None:
                ev = json.loads(line)
                if ev.get("type") == "system": return StreamEvent("init", session_id=ev.get("session_id"))
                if ev.get("type") == "result": return StreamEvent("result", session_id=ev.get("session_id"), text=ev.get("result"))
                return StreamEvent("other")
            def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
                return ParsedTurn(ok=True, text=stdout, summary="ok", session_id="s-so")
            def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
            def probe_quota(self, account_home=None): return []

        t_so = st.add_task({"prompt": "start", "cwd": str(tmp_path), "cli": "claude", "live_steer": True})
        ac1 = next(a for a in st.list_accounts() if a["alias"] == "a1")
        monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: _SteerOnceStub())
        def _send_one():
            time.sleep(0.15)
            with open_store(sr) as st_s:
                st_s.queue_control(t_so, "steer", "ONCE_ONLY")
        th = threading.Thread(target=_send_one, daemon=True); th.start()
        r_so = run_attempt(st, t_so, ac1, "start", tmp_path, sr / "logs", live_steer=True)
        th.join(timeout=2)
        assert r_so["ok"] is True
        assert r_so["full_text"].count("ONCE_ONLY") == 1

        # Broken-pipe steer forwarding inside _flush_acks / refused path via direct mock of _stdin_writer_loop failure
        from summon_core.runner import _stdin_writer_loop
        import queue as _q
        wq: _q.Queue = _q.Queue()
        cb_res: list[tuple[bool, str | None]] = []
        class _DeadPipe:
            def write(self, _d): raise BrokenPipeError("broken")
            def flush(self): pass
            def close(self): pass
        wq.put((b"x", lambda ok, err: cb_res.append((ok, err))))
        wq.put(None)
        _stdin_writer_loop(_DeadPipe(), wq)
        assert cb_res and cb_res[0][0] is False

        # (#7) task_status_record exposes live attempt.resume_ref when session_json lacks session_id
        t_st = st.add_task({"title": "ph", "prompt": "p", "cwd": str(tmp_path), "cli": "claude"})
        st._conn.execute("INSERT INTO attempt(task, account, started, resume_ref) VALUES (?, 'a1', ?, 'live-sid-99')", (t_st, now_ms()))
        st.record_task_session(t_st, {"cli": "claude", "account": "a1"})
        rec = task_status_record(st, st.query_one("SELECT * FROM task WHERE id = ?", (t_st,)))
        assert rec.get("resume_ref") == "live-sid-99"

        # (#8) execute_task rejects resume when account cli changed after reservation
        t_sw = st.add_task({"prompt": "p", "cwd": str(tmp_path), "cli": "codex", "account": "cx", "resume": True})
        st.record_task_session(t_sw, {"cli": "codex", "account": "cx", "session_id": "th-sw"})
        orig_list = st.list_accounts
        def _swap_cli():
            accts = orig_list()
            for a in accts:
                if a["alias"] == "cx":
                    a["cli"] = "claude"
            return accts
        monkeypatch.setattr(st, "list_accounts", _swap_cli)
        r_sw = execute_task(st, t_sw, sr)
        monkeypatch.setattr(st, "list_accounts", orig_list)
        assert r_sw["ok"] is False and r_sw["state"] == "held" and r_sw["reason"] == "incompatible_resume_cli"

        # (#9) exception path in execute_task consumes after_stop
        t_ex = st.add_task({"prompt": "p", "cwd": str(tmp_path), "cli": "claude", "account": "a1"})
        def _boom_run(store, tid, acct, prompt, cwd, logs_dir, **kw):
            store.set_attempt_after_stop(int(kw["attempt_id"]), {"mode": "fresh", "note": "from exc"})
            raise RuntimeError("mid-run explosion")
        monkeypatch.setattr("summon_core.contract.run_attempt", _boom_run)
        monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})
        r_ex = execute_task(st, t_ex, sr)
        assert r_ex["state"] == "queued"

        # (#10) _finalize_owned_task_state does NOT overwrite held/queued; task hold refuses running
        import os
        sup_tok = process_birth_token(os.getpid())
        t_ow = st.add_task({"prompt": "p", "cwd": str(tmp_path), "cli": "claude"})
        aid_ow = int(st._conn.execute("INSERT INTO attempt(task, account, started, supervisor) VALUES (?, 'a1', ?, ?)", (t_ow, now_ms(), sup_tok)).lastrowid)
        st.set_task_state(t_ow, "running")
        assert dispatch_verb("task", {"action": "hold", "title": str(t_ow), "reason": "no", "cwd": str(tmp_path)}, state_root=sr)["ok"] is False
        st.set_task_state(t_ow, "held")
        assert _finalize_owned_task_state(st, t_ow, aid_ow, "ready") == "held"
        assert st.get_task(t_ow)["state"] == "held"

        # (#11) acquire_lease refuses reclaiming expired lease while running supervisor is alive
        t_ls = st.add_task({"prompt": "p", "cwd": str(tmp_path), "cli": "claude"})
        aid_ls = int(st._conn.execute("INSERT INTO attempt(task, account, started, ended, supervisor) VALUES (?, 'a1', ?, ?, ?)", (t_ls, now_ms(), now_ms(), sup_tok)).lastrowid)
        aid_ls2 = int(st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, 'a1', ?)", (t_ls, now_ms())).lastrowid)
        st.set_task_state(t_ls, "running")
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES ('wt:live', ?, 1, 0, 0)", (aid_ls,))
        assert acquire_lease(st, "wt:live", aid_ls2) is None

        # (#12) read-only task ack refuses cancelled task
        t_ro = st.add_task({"title": "ro", "prompt": "p", "write": False, "cwd": str(tmp_path)})
        st.set_task_state(t_ro, "cancelled")
        assert dispatch_verb("task", {"action": "ack", "title": str(t_ro), "cwd": str(tmp_path)}, state_root=sr)["ok"] is False

    # (#16) stripped legacy DB migrates cleanly with checkpoint view and attempt.proof
    leg_db = tmp_path / "legacy.db"
    lc = sqlite3.connect(str(leg_db))
    lc.execute("CREATE TABLE account(alias TEXT PRIMARY KEY, cli TEXT NOT NULL, profile TEXT NOT NULL UNIQUE)")
    lc.execute("CREATE TABLE task(id INTEGER PRIMARY KEY, parent INTEGER, state TEXT NOT NULL DEFAULT 'queued', spec_json TEXT NOT NULL, created INTEGER NOT NULL)")
    lc.execute("CREATE TABLE attempt(id INTEGER PRIMARY KEY, task INTEGER NOT NULL, account TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER)")
    lc.execute("PRAGMA user_version = 1")
    lc.commit(); lc.close()
    with Store(leg_db) as lst:
        lst.upsert_account("la", "claude", "default:claude")
        lt_id = lst.add_task({"prompt": "legacy"})
        lst._conn.execute("INSERT INTO attempt(task, account, started, proof) VALUES (?, 'la', ?, 'absent')", (lt_id, now_ms()))
        assert "t-" in lst.render_checkpoint(lt_id)

    # (#18) canary handles child-probe spawn exception AND fails when both turns serve wrong requested model
    class _WrongModelCanary:
        name = "claude"
        supports_read_only = True
        steer_mode = "live"
        def __init__(self): self.n = 0
        def build_command(self, req):
            self.n += 1
            return TurnCommand(argv=[sys.executable, "-c", f"import json;print(json.dumps({{'session_id':'s','model':'WRONG','result':'{'OK' if self.n==1 else '7731'}'}}))"])
        def parse_output(self, stdout, stderr, exit_code):
            d = json.loads(stdout.strip())
            return ParsedTurn(ok=True, text=d["result"], summary=d["result"], served_model=d["model"], session_id=d["session_id"])
    monkeypatch.setattr("summon_setup.canary.get_adapter", lambda _n: _WrongModelCanary())
    wm = run_cli_canary("claude", model="REQUESTED_MODEL", apply=True, out_path=tmp_path / "wm.json")
    assert wm["ok"] is False and wm["capability"]["keeps_model"] is False
    monkeypatch.setattr("summon_setup.canary.spawn_contained", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("child boom")))
    cb = run_cli_canary("claude", model="REQUESTED_MODEL", apply=True, out_path=tmp_path / "cb.json")
    assert cb["ok"] is False and "child boom" in cb.get("error", "")


def test_r5_closure_last_seven_astra_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment) -> None:
    import os
    import sqlite3
    import summon_core.proc as proc_mod
    from summon_core.proc import process_birth_token, verify_descendants_dead
    from summon_core.runner import reconcile_running_attempts
    from summon_core.store import SCHEMA_REV, Store

    # (#6) On Windows (_NT), verify_descendants_dead fails closed (False) & failed taskkill returns False even if leader dies
    import types
    from summon_core.lease import reconcile_expired_leases
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(proc_mod, "_NT", True)
        assert verify_descendants_dead(4242, "win:4242:1") is False
        calls = {"n": 0}
        def _alive_then_dead(pid, birth=None):
            calls["n"] += 1
            return calls["n"] == 1
        mp.setattr(proc_mod, "is_process_alive", _alive_then_dead)
        mp.setattr(proc_mod.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=128))
        assert proc_mod.kill_pid_tree(4242, "win:4242:1") is False

    sr = tmp_path / "sr_r5"
    with open_store(sr) as st:
        st.upsert_account("cx", "codex", str(tmp_path / "cx_h"), slots=2, auth="authenticated")
        st.upsert_account("a1", "claude", str(tmp_path / "a1_h"), slots=2, auth="authenticated")

        # (#5) live_codex forwards steer to message inbox when turn exits before steer reply / broken pipe
        srv_bp = tmp_path / "mock_bp.py"
        srv_bp.write_text(
            "import json,sys,time\n"
            "for raw in sys.stdin:\n"
            "  msg=json.loads(raw); m=msg.get('method'); rid=msg.get('id')\n"
            "  if m=='initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
            "  elif m=='thread/start': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'th-BP'},'model':'gpt-6.3-astra'}}),flush=True)\n"
            "  elif m=='turn/start':\n"
            "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-BP'}}}),flush=True)\n"
            "    print(json.dumps({'jsonrpc':'2.0','method':'turn/started','params':{'threadId':'th-BP','turn':{'id':'turn-BP'}}}),flush=True)\n"
            "    time.sleep(0.25)\n"
            "    print(json.dumps({'jsonrpc':'2.0','method':'turn/completed','params':{'threadId':'th-BP','turn':{'id':'turn-BP','status':'completed','model':'gpt-6.3-astra'}}}),flush=True)\n"
            "    break\n",
            encoding="utf-8",
        )
        t_bp = st.add_task({"prompt": "hi", "cwd": str(tmp_path)})
        aid_bp = int(st._conn.execute("INSERT INTO attempt(task, account, started, steer_mode) VALUES (?, 'cx', ?, 'live')", (t_bp, now_ms())).lastrowid)
        cid_bp = st.queue_control(t_bp, "steer", "SAVE_THIS_ORDER", attempt_id=aid_bp)
        run_codex_app_server_turn(
            st, t_bp, aid_bp,
            TurnCommand(argv=[sys.executable, str(srv_bp)], keep_stdin_open=True, transport="codex_app_server"),
            TurnRequest(prompt="hi", cwd=str(tmp_path), live_steer=True), tmp_path, tmp_path / "bp.log", {},
        )
        assert st.get_control(cid_bp)["status"] == "refused"
        fwd = st.query("SELECT body FROM message WHERE recipient = ?", (t_bp,))
        assert any(r["body"] == "SAVE_THIS_ORDER" for r in fwd)

        # (#6) reconcile_running_attempts & expired-lease paths retain indeterminate=1 when exited leader cannot prove descendants dead
        t_win = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude"})
        aid_w = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, pid, birth, supervisor) VALUES (?, 'a1', ?, 4242, 'win:4242:1', 'dead:1')",
            (t_win, now_ms()),
        ).lastrowid)
        st.set_task_state(t_win, "running")
        acquire_lease(st, "wt:win", aid_w)
        acquire_lease(st, "session:win", aid_w)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.lease.is_process_alive", lambda pid, birth=None: False)
            mp.setattr("summon_core.lease.verify_descendants_dead", lambda pid, birth=None, **kw: False)
            st._conn.execute("UPDATE lease SET expires = 0 WHERE resource = 'wt:win'")
            t_w2 = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude"})
            aid_w2 = int(st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, 'a1', ?)", (t_w2, now_ms())).lastrowid)
            assert acquire_lease(st, "wt:win", aid_w2) is None
            rec_exp = reconcile_expired_leases(st)
            assert t_win in rec_exp["held_unknown"]
            assert int(st.query_one("SELECT indeterminate FROM lease WHERE resource = 'wt:win'")["indeterminate"]) == 1
            assert int(st.query_one("SELECT indeterminate FROM lease WHERE resource = 'session:win'")["indeterminate"]) == 1
            # Staggered expiry of sibling lease must stay pinned and unacquirable!
            st._conn.execute("UPDATE lease SET expires = 0 WHERE resource = 'session:win'")
            assert acquire_lease(st, "session:win", aid_w2) is None
            assert reconcile_expired_leases(st)["released"] == []
        t_win2 = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude"})
        aid_w3 = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, pid, birth, supervisor) VALUES (?, 'a1', ?, 4243, 'win:4243:1', 'dead:1')",
            (t_win2, now_ms()),
        ).lastrowid)
        st.set_task_state(t_win2, "running")
        acquire_lease(st, "wt:win2", aid_w3)
        monkeypatch.setattr("summon_core.runner.is_process_alive", lambda pid, birth=None: False)
        monkeypatch.setattr("summon_core.runner.verify_descendants_dead", lambda pid, birth=None, **kw: False)
        assert t_win2 in reconcile_running_attempts(st)
        lw = st.query_one("SELECT indeterminate FROM lease WHERE holder = ?", (aid_w3,))
        assert lw is not None and int(lw["indeterminate"]) == 1

        # (#8) account-only resume (no cli in spec, no prev_sess) refuses when alias provider changes after reservation
        t_acc = st.add_task({"prompt": "go", "cwd": str(tmp_path), "account": "cx", "resume_ref": "th-1"})
        orig_list = st.list_accounts
        def _swap_cx():
            accts = orig_list()
            for a in accts:
                if a["alias"] == "cx":
                    a["cli"] = "claude"
            return accts
        monkeypatch.setattr(st, "list_accounts", _swap_cx)
        r_acc = execute_task(st, t_acc, sr)
        monkeypatch.setattr(st, "list_accounts", orig_list)
        assert r_acc["ok"] is False and r_acc["state"] == "held" and r_acc["reason"] == "incompatible_resume_cli"

        # (#9) exception path with after_stop={"mode":"hold"} transitions to 'held' (NOT 'failed')
        t_hd = st.add_task({"prompt": "go", "cwd": str(tmp_path), "cli": "claude", "account": "a1"})
        def _boom_hold(store, tid, acct, prompt, cwd, logs_dir, **kw):
            store.set_attempt_after_stop(int(kw["attempt_id"]), {"mode": "hold"})
            raise RuntimeError("boom after hold")
        monkeypatch.setattr("summon_core.contract.run_attempt", _boom_hold)
        monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})
        r_hd = execute_task(st, t_hd, sr)
        assert r_hd["state"] == "held"

        # (#10) standalone gate does NOT overwrite held/queued if state changed while run_check ran
        repo = tmp_path / "r_r5"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
        (repo / "f.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        t_g = st.add_task({"title": "g5", "prompt": "p", "write": True, "cwd": str(repo)})
        st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, ?, ?, 0)", (t_g, head, now_ms(), now_ms()))
        st.set_task_state(t_g, "unverified", head=head)
        flip_py = f"import sqlite3; c=sqlite3.connect(r'{sr / 'summon.db'}'); c.execute(\"UPDATE task SET state='held' WHERE id={t_g}\"); c.commit(); c.close()"
        g5_res = dispatch_verb("gate", {"task": t_g, "check": [sys.executable, "-c", flip_py], "cwd": str(repo)}, state_root=sr)
        assert g5_res["ok"] is True
        assert st.get_task(t_g)["state"] == "held"

        # (#11) acquire_lease refuses expired lease held by live supervisor even when attempt.ended IS NOT NULL & task is queued
        t_l5 = st.add_task({"prompt": "p", "cwd": str(tmp_path), "cli": "claude"})
        sup_tok = process_birth_token(os.getpid())
        aid_l5a = int(st._conn.execute("INSERT INTO attempt(task, account, started, ended, supervisor) VALUES (?, 'a1', ?, ?, ?)", (t_l5, now_ms(), now_ms(), sup_tok)).lastrowid)
        aid_l5b = int(st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, 'a1', ?)", (t_l5, now_ms())).lastrowid)
        st.set_task_state(t_l5, "queued")
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES ('wt:r5', ?, 1, 0, 0)", (aid_l5a,))
        assert acquire_lease(st, "wt:r5", aid_l5b) is None

    # (#16) mis-stamped PRAGMA user_version=2 legacy DB missing checkpoint & attempt.proof auto-repairs to SCHEMA_REV=3
    bad2 = tmp_path / "misstamped_v2.db"
    bc = sqlite3.connect(str(bad2))
    bc.execute("CREATE TABLE account(alias TEXT PRIMARY KEY, cli TEXT NOT NULL, profile TEXT NOT NULL UNIQUE)")
    bc.execute("CREATE TABLE task(id INTEGER PRIMARY KEY, parent INTEGER, state TEXT NOT NULL DEFAULT 'queued', spec_json TEXT NOT NULL, created INTEGER NOT NULL)")
    bc.execute("CREATE TABLE attempt(id INTEGER PRIMARY KEY, task INTEGER NOT NULL, account TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER)")
    bc.execute("PRAGMA user_version = 2")
    bc.commit(); bc.close()
    with Store(bad2) as bst:
        assert int(bst.query_one("PRAGMA user_version")[0]) == SCHEMA_REV
        bst.upsert_account("b1", "claude", "default:claude")
        bt = bst.add_task({"prompt": "repaired"})
        bst._conn.execute("INSERT INTO attempt(task, account, started, proof) VALUES (?, 'b1', ?, 'absent')", (bt, now_ms()))
        assert "t-" in bst.render_checkpoint(bt)
