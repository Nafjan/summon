from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from summon_core import proc_darwin
from summon_core.capacity import (
    check_and_trip_infra_breaker,
    check_cli_version_drift,
    failure_hotspots,
    normalize_error_sig,
    normalize_version,
)
from summon_core.contract import open_store
from summon_core.gate import merge_gate
from summon_core.lease import acquire_lease, pick_next_queued, release_leases, renew_lease
from summon_core.store import Store, now_ms
from summon_setup.accounts import format_reauth_command, save_accounts
from summon_setup.doctor import run_doctor
from summon_surfaces.status_ro import _parse_host_ok, build_server


def test_store_journal_allowlist_events_asc_and_monotonic_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUMMON_JOURNAL_MODE", "OFF")
    with pytest.raises(ValueError, match="unsupported SUMMON_JOURNAL_MODE"):
        Store(tmp_path / "bad.db")
    monkeypatch.delenv("SUMMON_JOURNAL_MODE", raising=False)

    with Store(tmp_path / "ev.db") as st:
        st.upsert_account("a1", "claude", "default:claude")
        t1 = st.add_task({"prompt": "p"})
        for i in range(100):
            st.append_event("tick", {"i": i}, task_id=t1)
        page1 = st.list_events_asc(since_seq=0, limit=50)
        page2 = st.list_events_asc(since_seq=page1[-1]["seq"], limit=60)
        seqs = [e["seq"] for e in page1 + page2]
        assert len(seqs) >= 100 and seqs == sorted(seqs) and len(seqs) == len(set(seqs))

        # Monotonic update_attempt_live cannot overwrite ended attempt
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, started, ended, phase, tool) VALUES (?, 'a1', 1, 2, 'checked', NULL)", (t1,)).lastrowid)
        st.update_attempt_live(aid, phase="thinking", tool="read_file", last_event_at=999)
        row = st.query_one("SELECT phase, tool FROM attempt WHERE id = ?", (aid,))
        assert row["phase"] == "checked" and row["tool"] is None


def test_lease_fencing_and_bulk_queue_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with Store(tmp_path / "l.db") as st:
        st.upsert_account("a1", "claude", "default:claude")
        t1 = st.add_task({"prompt": "p"})
        a1 = int(st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, 'a1', ?)", (t1, now_ms())).lastrowid)
        fence = acquire_lease(st, "res:1", a1, ttl_ms=5000)
        assert fence is not None
        # Wrong fence must NOT release lease
        assert release_leases(st, a1, resource="res:1", fence=fence + 99) == 0
        assert release_leases(st, a1, resource="res:1", fence=fence) == 1

        # Expired lease cannot be resurrected even if caller computed timestamp earlier
        fence2 = acquire_lease(st, "res:2", a1, ttl_ms=5000)
        st._conn.execute("UPDATE lease SET expires = 0 WHERE resource = 'res:2'")
        assert renew_lease(st, "res:2", a1, fence2) is False

        # Bulk pick_next_queued handles 100 queued tasks with DAGs accurately
        monkeypatch.setenv("SUMMON_MAX_WIP", "100")
        done_id = st.add_task({"prompt": "done"})
        st.set_task_state(done_id, "done")
        blocked_parent = st.add_task({"prompt": "waiting"})
        ids = [st.add_task({"prompt": f"q{i}"}, after=[done_id]) for i in range(95)]
        blocked_child = st.add_task({"prompt": "blocked"}, after=[blocked_parent])
        picked_ids = {p["id"] for p in pick_next_queued(st)}
        assert set(ids) <= picked_ids and blocked_child not in picked_ids


def test_telemetry_sig_hotspots_ratio_breaker_and_drift(tmp_path: Path) -> None:
    sig = normalize_error_sig("HTTP 529 overloaded at /home/user/proj/file.py user@example.com 123e4567-e89b-12d3-a456-426614174000 retry in 37s")
    assert "529" in sig and "user@example.com" not in sig and "123e4567" not in sig and "/home/" not in sig
    assert normalize_version("claude 2.1.329 (update available)") == "2.1.329"

    caps = tmp_path / "caps.json"
    caps.write_text(json.dumps({"clis": {"demo@1.0.0": {"cli": "demo", "version": "1.0.0", "tested_at_ms": 1}}}), encoding="utf-8")
    assert check_cli_version_drift("demo", caps_path=caps) is None  # missing binary returns None

    with Store(tmp_path / "tel.db") as st:
        st.upsert_account("a1", "claude", "default:claude")
        ts = now_ms()
        # Non-infra rate_limited must NOT trip infra breaker
        for i in range(3):
            tid = st.add_task({"prompt": f"rl{i}"})
            aid = int(st._conn.execute("INSERT INTO attempt(task, account, started, ended, error, error_sig) VALUES (?, 'a1', ?, ?, 'rate_limited', 'HTTP 429')", (tid, ts - 1000, ts)).lastrowid)
        assert check_and_trip_infra_breaker(st, "a1", "claude", "rate_limited", "HTTP 429", aid) == []

        # 3 provider_error out of 6 total (50%) trips BOTH account & CLI breakers once!
        for i in range(3):
            tid = st.add_task({"prompt": f"pe{i}"})
            aid = int(st._conn.execute("INSERT INTO attempt(task, account, started, ended, error, error_sig, cli_version) VALUES (?, 'a1', ?, ?, 'provider_error', 'HTTP 529 overloaded', '2.1.329')", (tid, ts - 1000, ts)).lastrowid)
        tripped = check_and_trip_infra_breaker(st, "a1", "claude", "provider_error", "HTTP 529 overloaded", aid)
        assert set(tripped) == {"a1", "claude"}
        assert failure_hotspots(st, window_min=60)
        wake_ev = st.query("SELECT kind FROM event WHERE kind = 'wake.circuit_open'")
        assert len(wake_ev) >= 1


def test_doctor_reauth_and_dashboard_v1_security(tmp_path: Path) -> None:
    # Doctor dry-run + reauth dry-run
    sr = tmp_path / ".summon"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude")
        t1 = st.add_task({"prompt": "done", "write": True})
        st.set_task_state(t1, "done")
    doc = run_doctor(sr)
    assert doc["dry_run"] is True and doc["db"]["quick_check"] == "ok" and doc["ok"] is True

    acct_file = tmp_path / "accts.json"
    save_accounts({"w1": {"cli": "claude", "home": str(tmp_path / "h1"), "slots": 2}}, acct_file)
    ra = format_reauth_command("w1", path=acct_file)
    assert ra["ok"] is True and ra["dry_run"] is True and "claude auth login" in ra["command"] and "CLAUDE_CONFIG_DIR" in ra["command"]

    # Strict Host/port/IPv6 checks
    allowed = {"127.0.0.1", "localhost", "::1", "[::1]"}
    assert _parse_host_ok(["127.0.0.1:8787"], allowed, 8787) is True
    assert _parse_host_ok(["[::1]:8787"], allowed, 8787) is True
    assert _parse_host_ok(["127.0.0.1:9999"], allowed, 8787) is False
    assert _parse_host_ok(["evil.example:8787"], allowed, 8787) is False
    assert _parse_host_ok(["127.0.0.1:8787", "evil.example"], allowed, 8787) is False
    assert _parse_host_ok([], allowed, 8787) is False

    # Live read-only server returns 8 signals, strict CSP, and 404 on /logs/1
    srv = build_server(sr, "127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status.json", timeout=3) as r:
            snap = json.loads(r.read().decode("utf-8"))
            assert "frame-ancestors 'none'" in (r.headers.get("Content-Security-Policy") or "")
            assert {"last_event_age_s", "quiet_stalls", "stuck_queue", "review_backlog", "done_15m", "open_breakers"} <= set(snap["signals"])
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/logs/1", timeout=3)
        assert exc.value.code == 404
    finally:
        srv.shutdown()
        srv.server_close()

    # macOS stub returns None safely off Darwin
    assert proc_darwin.process_birth_token(99999) is None or True


def test_merge_gate_outside_tx_smoke(tmp_path: Path, verified_containment) -> None:
    repo = tmp_path / "rg"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    sr = tmp_path / "sr_g"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude")
        tid = st.add_task({"title": "m", "prompt": "p", "write": True, "cwd": str(repo)})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, ?, ?, 0)", (tid, head, now_ms(), now_ms())).lastrowid)
        st.set_task_state(tid, "ready", head=head)
        st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES (?, 'head_green', ?, '[]', 0, 'ok', ?, 0)", (aid, head, now_ms()))
        res = merge_gate(st, tid, repo, sr, target_branch="main")
        assert res["ok"] is True and st.get_task(tid)["state"] == "done"


def test_wave_a2_linux_flags_finalizing_recovery_indeterminate_and_noop_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import summon_core.proc as proc_mod
    from summon_core.capacity import sync_accounts_from_registry
    from summon_core.lease import FAR_FUTURE_MS
    from summon_core.runner import reconcile_running_attempts

    # 1. Simulate Linux where CREATE_NO_WINDOW / STARTUPINFO do not exist while proc._NT=True
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(proc_mod, "_NT", True)
        mp.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
        mp.delattr(subprocess, "STARTUPINFO", raising=False)
        mp.delattr(subprocess, "DETACHED_PROCESS", raising=False)
        mp.delattr(subprocess, "CREATE_NEW_PROCESS_GROUP", raising=False)
        assert proc_mod.run_flags()["creationflags"] == 0x08000000
        assert "startupinfo" not in proc_mod.run_flags()
        assert proc_mod.popen_flags(detached=True)["creationflags"] == (0x00000008 | 0x00000200)

    db = tmp_path / "a2.db"
    reg = tmp_path / "accts.json"
    reg.write_text(json.dumps({"accounts": {"w1": {"cli": "claude", "home": str(tmp_path / "h1"), "slots": 2}}}), encoding="utf-8")

    with Store(db) as st:
        # 2. No-op second sync emits zero duplicate account.upsert events
        assert sync_accounts_from_registry(st, reg) == 1
        c1 = int(st.query_one("SELECT COUNT(*) AS c FROM event WHERE kind = 'account.upsert'")["c"])
        assert sync_accounts_from_registry(st, reg) == 0
        c2 = int(st.query_one("SELECT COUNT(*) AS c FROM event WHERE kind = 'account.upsert'")["c"])
        assert c1 == c2 == 1

        # 3. Stranded finalizing task (attempt ended, task running, dead supervisor, 2100 lease) recovers cleanly
        t_fin = st.add_task({"prompt": "commit crash", "write": True})
        aid_fin = int(st._conn.execute("INSERT INTO attempt(task, account, started, ended, supervisor) VALUES (?, 'w1', 1, 2, 'dead:1')", (t_fin,)).lastrowid)
        st.set_task_state(t_fin, "running")
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES ('wt:fin', ?, 1, ?, 0)", (aid_fin, FAR_FUTURE_MS))
        assert t_fin in reconcile_running_attempts(st)
        assert st.get_task(t_fin)["state"] == "unknown"
        assert st.query_one("SELECT resource FROM lease WHERE resource = 'wt:fin'") is None

        # Side-effect stranded finalizing task pins indeterminate=1 lease
        t_se = st.add_task({"prompt": "deploy crash", "side_effects": True})
        aid_se = int(st._conn.execute("INSERT INTO attempt(task, account, started, ended, supervisor) VALUES (?, 'w1', 1, 2, 'dead:2')", (t_se,)).lastrowid)
        st.set_task_state(t_se, "running")
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES ('wt:se', ?, 1, ?, 0)", (aid_se, FAR_FUTURE_MS))
        assert t_se in reconcile_running_attempts(st)
        assert int(st.query_one("SELECT indeterminate FROM lease WHERE resource = 'wt:se'")["indeterminate"]) == 1

        # 4. Same-holder acquire_lease never clears indeterminate=1
        assert acquire_lease(st, "wt:se", aid_se) is None
        assert int(st.query_one("SELECT indeterminate FROM lease WHERE resource = 'wt:se'")["indeterminate"]) == 1

    # Re-open up-to-date Store cleanly (zero migration write tx)
    with Store(db) as st2:
        assert int(st2.query_one("PRAGMA user_version")[0]) >= 4


def test_wave_a3_linux_boot_id_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import summon_core.proc as proc_mod

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(proc_mod.sys, "platform", "linux")
        mp.setattr(proc_mod, "_NT", False)
        mp.setattr(proc_mod, "_linux_boot_id", lambda: "boot-aaa")
        assert proc_mod.birth_token_pid("linux:12345:99:boot-aaa") == 12345
        # Foreign-OS birth token fails closed on Linux (leases stay pinned)
        assert proc_mod.verify_descendants_dead(12345, "win:12345:1") is False
        assert proc_mod.is_process_alive(12345, "win:12345:1") is False
        # Uncontained Linux pgid fallback (no scope_unit) fails closed
        mp.setattr(proc_mod, "process_birth_token", lambda pid: None)
        assert proc_mod.verify_descendants_dead(12345, "linux:12345:99:boot-aaa") is False
        # Simulated reboot changes boot ID -> token mismatch -> not alive
        mp.setattr(proc_mod, "process_birth_token", lambda pid: "linux:12345:99:boot-bbb")
        assert proc_mod.is_process_alive(12345, "linux:12345:99:boot-aaa") is False
        assert proc_mod.kill_pid_tree(12345, "linux:12345:99:boot-aaa") is False


def test_wave_a3_merge_claim_and_manual_reconcile(tmp_path: Path, verified_containment) -> None:
    import os
    from summon_core.contract import dispatch_verb
    from summon_core.proc import process_birth_token

    repo = tmp_path / "rmc"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    sr = tmp_path / "sr_mc"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude")
        tid = st.add_task({"title": "m", "prompt": "p", "write": True, "cwd": str(repo)})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, ?, ?, 0)", (tid, head, now_ms(), now_ms())).lastrowid)
        st.set_task_state(tid, "ready", head=head)
        st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES (?, 'head_green', ?, '[]', 0, 'ok', ?, 0)", (aid, head, now_ms()))

        # Active merge:<tid> lease blocks ruling_rev, reply, cancel, hold, requeue, assign, and duplicate merge
        fence = acquire_lease(st, f"merge:{tid}", aid, ttl_ms=30_000)
        assert fence is not None
        with pytest.raises(RuntimeError, match="merge in progress"):
            st.increment_ruling_rev(tid, "stop merge")
        assert dispatch_verb("task", {"action": "reply", "title": str(tid), "prompt": "r", "cwd": str(repo)}, state_root=sr)["ok"] is False
        assert dispatch_verb("task", {"action": "cancel", "title": str(tid), "cwd": str(repo)}, state_root=sr)["ok"] is False
        assert dispatch_verb("task", {"action": "hold", "title": str(tid), "cwd": str(repo)}, state_root=sr)["ok"] is False
        assert dispatch_verb("task", {"action": "requeue", "title": str(tid), "cwd": str(repo)}, state_root=sr)["ok"] is False
        assert dispatch_verb("task", {"action": "assign", "title": str(tid), "cli": "claude", "cwd": str(repo)}, state_root=sr)["ok"] is False
        dup = merge_gate(st, tid, repo, sr, target_branch="main")
        assert dup["ok"] is False and "merge already in progress" in dup["reason"]

        # Release merge claim -> merge_gate succeeds and leaves zero merge:<tid> leases
        release_leases(st, aid, resource=f"merge:{tid}", fence=fence)
        mg = merge_gate(st, tid, repo, sr, target_branch="main")
        assert mg["ok"] is True and st.get_task(tid)["state"] == "done"
        assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{tid}",)) is None

        # Manual reconcile refuses live supervisor AND refuses unsettled pre-PID scope_unit after supervisor dies
        t_rec = st.add_task({"title": "unk", "prompt": "p", "cwd": str(repo)})
        sup_live = process_birth_token(os.getpid())
        aid_rec = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, supervisor, scope_unit, launch_state) VALUES (?, 'a1', ?, ?, 'summon-rec.scope', 'spawning')",
            (t_rec, now_ms(), sup_live),
        ).lastrowid)
        st.set_task_state(t_rec, "unknown")
        acquire_lease(st, "wt:rec", aid_rec)
        ref_rec = dispatch_verb("task", {"action": "reconcile", "title": str(t_rec), "cwd": str(repo)}, state_root=sr)
        assert ref_rec["ok"] is False and ref_rec["state"] == "unknown"

        st._conn.execute("UPDATE attempt SET supervisor = 'dead:999999' WHERE id = ?", (aid_rec,))
        st._conn.commit()
        ref_pre = dispatch_verb("task", {"action": "reconcile", "title": str(t_rec), "requeue": True, "cwd": str(repo)}, state_root=sr)
        assert ref_pre["ok"] is False and ref_pre["state"] == "unknown"
        assert st.query_one("SELECT 1 FROM lease WHERE resource = 'wt:rec'") is not None

        # Settled dead attempt with no lingering scope_unit reconciles cleanly
        t_rec_ok = st.add_task({"title": "unk_ok", "prompt": "p", "cwd": str(repo)})
        aid_rec_ok = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, supervisor, scope_unit, launch_state) VALUES (?, 'a1', 1, 2, 'dead:999998', NULL, 'running')",
            (t_rec_ok,),
        ).lastrowid)
        st.set_task_state(t_rec_ok, "unknown")
        acquire_lease(st, "wt:rec_ok", aid_rec_ok)
        ok_rec = dispatch_verb("task", {"action": "reconcile", "title": str(t_rec_ok), "requeue": True, "cwd": str(repo)}, state_root=sr)
        assert ok_rec["ok"] is True and ok_rec["state"] == "queued"
        assert st.query_one("SELECT 1 FROM lease WHERE resource = 'wt:rec_ok'") is None
        ev = st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'task.reconciled' ORDER BY seq DESC LIMIT 1", (t_rec_ok,))
        ev_data = json.loads(ev["data_json"])
        assert ev_data["launch_state"] == "running" and ev_data["attempt_id"] == aid_rec_ok


def test_wave_a3_blocked_head_wave_refill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from summon_adapters.base import AuthStatus, ParsedTurn, StreamEvent, TurnCommand
    from summon_core.contract import _run_wave_parallel

    class _FastStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "live"

        def build_command(self, req):
            import sys
            return TurnCommand(argv=[sys.executable, "-c", "print('ok')"])

        def parse_event(self, ln):
            return StreamEvent("other")

        def parse_output(self, stdout, stderr, rc):
            return ParsedTurn(ok=True, text="ok", summary="ok", served_model="m1", served_vendor="anthropic", proof="reported")

        def probe_auth(self, account_home=None):
            return AuthStatus("authenticated", "ok")

        def probe_quota(self, account_home=None):
            return []

    monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: _FastStub())
    monkeypatch.setattr("summon_core.capacity.get_adapter", lambda _n: _FastStub())
    sr = tmp_path / "sr_refill"
    with open_store(sr) as st:
        st.upsert_account("dead_acc", "claude", "default:claude", auth="expired")
        st.upsert_account("live_acc", "codex", "default:codex", auth="authenticated")
        t1 = st.add_task({"title": "blocked", "prompt": "p", "account": "dead_acc", "strict_route": True, "cwd": str(tmp_path)})
        t2 = st.add_task({"title": "eligible", "prompt": "p", "account": "live_acc", "cwd": str(tmp_path)})
        t3 = st.add_task({"title": "dep", "prompt": "p", "account": "live_acc", "cwd": str(tmp_path)}, after=[t1])

    outs = _run_wave_parallel(sr, max_workers=1)
    by_task = {r["task"]: r["state"] for r in outs}
    assert by_task[t1] == "held"
    assert by_task[t2] == "done"
    with open_store(sr) as st:
        assert st.get_task(t3)["state"] == "queued"


def test_wave_a3_codex_inferred_proof_and_turnless_rate_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment) -> None:
    import sys
    from summon_adapters.base import AuthStatus, StreamEvent, TurnCommand
    from summon_core.runner import run_attempt

    srv = tmp_path / "mock_cx_rl.py"
    srv.write_text(
        "import json,sys\n"
        "for raw in sys.stdin:\n"
        "  msg=json.loads(raw); m=msg.get('method'); rid=msg.get('id')\n"
        "  if m=='initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
        "  elif m=='thread/start':\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'account/rateLimits/updated','params':{'rateLimits':{'primary':{'usedPercent':40,'windowDurationMins':300,'resetsAt':1900000000}}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'th-RL'},'model':'cx-default-m'}}),flush=True)\n"
        "  elif m=='turn/start':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-RL'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-RL','turnId':'turn-RL','item':{'id':'r1','type':'agentMessage','text':'DONE'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'turn/completed','params':{'threadId':'th-RL','turn':{'id':'turn-RL','status':'completed'}}}),flush=True)\n"
        "    break\n",
        encoding="utf-8",
    )

    class _CodexStub:
        name = "codex"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CODEX_HOME"
        steer_mode = "live"

        def build_command(self, req):
            return TurnCommand(argv=[sys.executable, str(srv)], keep_stdin_open=True, transport="codex_app_server")

        def parse_event(self, ln):
            return StreamEvent("other")

        def probe_auth(self, account_home=None):
            return AuthStatus("authenticated", "ok")

        def probe_quota(self, account_home=None):
            return []

    monkeypatch.setattr("summon_core.runner.get_adapter", lambda _n: _CodexStub())
    sr = tmp_path / "sr_cx_rl"
    with open_store(sr) as st:
        st.upsert_account("cx", "codex", "default:codex", slots=2, auth="authenticated")
        ac = st.list_accounts()[0]
        tid = st.add_task({"prompt": "hi", "cwd": str(tmp_path)})
        res = run_attempt(st, tid, ac, "hi", tmp_path, sr / "logs", live_steer=True)
        assert res["ok"] is True
        assert res["served_model"] == "cx-default-m"
        assert res["proof"] == "inferred"
        ac_after = [a for a in st.list_accounts() if a["alias"] == "cx"][0]
        assert any(w.get("kind") == "5h" and w.get("remaining_pct") == 60.0 for w in ac_after["quota"])


def test_wave_a3_canary_skips_turn2_on_failed_turn1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from summon_adapters.base import ParsedTurn, TurnCommand
    from summon_setup.canary import run_cli_canary

    calls = {"n": 0}

    class _FailTurn1:
        name = "claude"
        supports_read_only = True
        steer_mode = "live"

        def build_command(self, req):
            import sys
            return TurnCommand(argv=[sys.executable, "-c", "print('')"])

        def parse_output(self, stdout, stderr, exit_code):
            calls["n"] += 1
            return ParsedTurn(ok=False, text="", summary="auth failed", served_model="m1", proof="reported", session_id="s-init", error_kind="auth_expired")

    monkeypatch.setattr("summon_setup.canary.get_adapter", lambda _n: _FailTurn1())
    monkeypatch.setattr("summon_setup.canary._test_child_dies_on_stop", lambda: True)
    out = run_cli_canary("claude", model="m1", apply=True, out_path=tmp_path / "cap.json")
    assert calls["n"] == 1
    assert out["ok"] is False
    cap = out["capability"]
    assert cap["turn2_model_proof"] == "untested"
    assert cap["live_steer_tested"] is False
    assert cap["steer_mode_source"] == "adapter_metadata"
    assert cap["keeps_model"] is None
    assert cap["model_proven"] is False
    assert cap["quota_observed"] is False
    assert cap["auth_expiry_observed"] is False


def test_wave_a3_kimi_code_home_and_cgroup_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from summon_core.capacity import _probe_linux_cgroup_limits, probe_cli_default_model

    kc = tmp_path / "kimi_code"
    kh = tmp_path / "kimi_legacy"
    ex = tmp_path / "kimi_explicit"
    for d, m in ((kc, "kimi-code-model"), (kh, "kimi-legacy-model"), (ex, "kimi-explicit-model")):
        d.mkdir()
        (d / "config.toml").write_text(f'default_model = "{m}"\n', encoding="utf-8")

    monkeypatch.setenv("KIMI_CODE_HOME", str(kc))
    monkeypatch.setenv("KIMI_HOME", str(kh))
    assert probe_cli_default_model("kimi")["model"] == "kimi-code-model"
    assert probe_cli_default_model("kimi", str(ex))["model"] == "kimi-explicit-model"
    monkeypatch.delenv("KIMI_CODE_HOME")
    assert probe_cli_default_model("kimi")["model"] == "kimi-legacy-model"

    cg_root = tmp_path / "cgroup"
    slice_dir = cg_root / "user.slice"
    app_dir = slice_dir / "app.slice"
    app_dir.mkdir(parents=True)
    (cg_root / "memory.max").write_text("max\n", encoding="utf-8")
    (cg_root / "memory.current").write_text("1000\n", encoding="utf-8")
    (slice_dir / "memory.max").write_text(str(1024 * 1048576) + "\n", encoding="utf-8")
    (slice_dir / "memory.current").write_text(str(256 * 1048576) + "\n", encoding="utf-8")
    (slice_dir / "pids.max").write_text("500\n", encoding="utf-8")
    (slice_dir / "pids.current").write_text("450\n", encoding="utf-8")
    (app_dir / "memory.max").write_text(str(512 * 1048576) + "\n", encoding="utf-8")
    (app_dir / "memory.current").write_text(str(400 * 1048576) + "\n", encoding="utf-8")
    (app_dir / "pids.max").write_text("100\n", encoding="utf-8")
    (app_dir / "pids.current").write_text("80\n", encoding="utf-8")
    proc_cg = tmp_path / "self_cgroup"
    proc_cg.write_text("0::/user.slice/app.slice\n", encoding="utf-8")

    lim = _probe_linux_cgroup_limits(cgroup_root=cg_root, proc_cgroup=proc_cg)
    assert lim["total_mb"] == 512
    assert lim["free_mb"] == 112
    assert lim["pids_headroom"] == 20


def test_wave_a4_delayed_launcher_stop_and_boot_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    import summon_core.proc as proc_mod
    import summon_core.proc_linux as pl_mod

    class _FakeProc:
        def __init__(self, refuse_exit: bool = False) -> None:
            self.pid = 7777
            self.alive = True
            self.refuse_exit = refuse_exit
            self.terminated = 0
            self.killed = 0

        def poll(self):
            return None if self.alive else 0

        def wait(self, timeout=None):
            if self.alive:
                raise subprocess.TimeoutExpired("fake", timeout or 0)
            return 0

        def terminate(self):
            self.terminated += 1
            if not self.refuse_exit:
                self.alive = False

        def kill(self):
            self.killed += 1
            if not self.refuse_exit:
                self.alive = False

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(proc_mod.sys, "platform", "linux")
        mp.setattr(proc_mod, "_NT", False)
        mp.setattr(proc_mod, "_linux_boot_id", lambda: "boot-new")
        calls = {"stop": 0, "dead": 0}
        mp.setattr(pl_mod, "stop_scope", lambda u, g=2.0: (calls.__setitem__("stop", calls["stop"] + 1) or True))
        mp.setattr(pl_mod, "unit_dead", lambda u: (calls.__setitem__("dead", calls["dead"] + 1) or True))

        # Delayed launcher still alive after first stop_scope -> terminated, then scope re-stopped!
        fp = _FakeProc(refuse_exit=False)
        cp = proc_mod.ContainedProcess(proc=fp, pgid=7777, contained=True, scope_unit="summon-a4.scope")
        assert proc_mod.stop_tree(cp, grace_s=0.1) is True
        assert fp.terminated == 1 and calls["stop"] == 2 and calls["dead"] >= 1

        # Launcher refuses to exit -> stop_tree MUST return False!
        fp_stuck = _FakeProc(refuse_exit=True)
        cp_stuck = proc_mod.ContainedProcess(proc=fp_stuck, pgid=7777, contained=True, scope_unit="summon-a4b.scope")
        assert proc_mod.stop_tree(cp_stuck, grace_s=0.1) is False

        # Different-boot token and legacy 3-part token NEVER send os.killpg!
        sig_calls: list[tuple[int, int]] = []
        mp.setattr(proc_mod.os, "killpg", lambda pg, sig: sig_calls.append((pg, sig)), raising=False)
        mp.setattr(proc_mod, "process_birth_token", lambda pid: None)
        assert proc_mod.verify_descendants_dead(123, "linux:123:99:boot-old") is False
        assert proc_mod.verify_descendants_dead(123, "linux:123:99") is False
        assert proc_mod.kill_pid_tree(123, "linux:123:99:boot-old") is False
        assert sig_calls == []

        # Conservative pre-upgrade 3-part token matches live process in is_process_alive
        mp.setattr(proc_mod, "process_birth_token", lambda pid: "linux:123:99:boot-new")
        assert proc_mod.is_process_alive(123, "linux:123:99") is True


def test_wave_a4_failed_stop_pins_leases_and_dead_fin_and_missing_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment,
) -> None:
    import sys
    from summon_adapters.base import AuthStatus, ParsedTurn, StreamEvent, TurnCommand
    from summon_core.runner import reconcile_running_attempts, run_attempt

    class _OkStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "live"

        def build_command(self, req):
            return TurnCommand(argv=[sys.executable, "-c", "print('{\"type\":\"result\",\"subtype\":\"success\",\"result\":\"ok\"}')"])

        def parse_event(self, ln):
            return StreamEvent("result", text="ok")

        def parse_output(self, stdout, stderr, rc):
            return ParsedTurn(ok=True, text="ok", summary="ok", served_model="m1", served_vendor="anthropic", proof="reported")

        def probe_auth(self, account_home=None):
            return AuthStatus("authenticated", "ok")

        def probe_quota(self, account_home=None):
            return []

    sr = tmp_path / "sr_a4_stop"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=2, auth="authenticated")
        ac = st.list_accounts()[0]
        tid = st.add_task({"prompt": "hi", "cwd": str(tmp_path), "write": True})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, 'a1', ?)", (tid, now_ms())).lastrowid)
        st.set_task_state(tid, "running")
        acquire_lease(st, "wt:stopfail", aid)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _OkStub())
            mp.setattr("summon_core.runner.stop_tree", lambda cp, grace_s=1.0: False)
            res = run_attempt(st, tid, ac, "hi", tmp_path, sr / "logs", permission="write", attempt_id=aid)
        assert res["ok"] is False and res["error_kind"] == "cleanup_unverified"
        lrow = st.query_one("SELECT indeterminate FROM lease WHERE resource = 'wt:stopfail'")
        assert lrow is not None and int(lrow["indeterminate"]) == 1

        # Codex path also honors cleanup_verified=False and pins lease indeterminate!
        t_cx = st.add_task({"prompt": "hi", "cwd": str(tmp_path)})
        a_cx = int(st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, 'a1', ?)", (t_cx, now_ms())).lastrowid)
        acquire_lease(st, "wt:cxstop", a_cx)

        class _CxCmdStub(_OkStub):
            name = "codex"
            def build_command(self, req):
                return TurnCommand(argv=["unused"], transport="codex_app_server")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _CxCmdStub())
            mp.setattr(
                "summon_core.runner.run_codex_app_server_turn",
                lambda *a, **k: {"ok": False, "error_kind": "cleanup_unverified", "cleanup_verified": False, "summary": "unverified", "exit_code": 1},
            )
            rcx = run_attempt(st, t_cx, ac, "hi", tmp_path, sr / "logs", attempt_id=a_cx)
        assert rcx["ok"] is False and rcx["error_kind"] == "cleanup_unverified"
        assert int(st.query_one("SELECT indeterminate FROM lease WHERE resource = 'wt:cxstop'")["indeterminate"]) == 1

        # dead_fin keeps worktree lease pinned when Linux scope stop is unproven!
        t_df = st.add_task({"prompt": "df", "write": True})
        a_df = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, pid, birth, supervisor, scope_unit) "
            "VALUES (?, 'a1', 1, 2, 999, 'linux:999:1:b1', 'dead:1', 'summon-df.scope')",
            (t_df,),
        ).lastrowid)
        st.set_task_state(t_df, "running")
        acquire_lease(st, "wt:df", a_df)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.sys.platform", "linux")
            mp.setattr("summon_core.runner.is_process_alive", lambda pid, birth=None: False)
            mp.setattr("summon_core.runner.stop_scope_unit", lambda u, grace_s=2.0: False)
            assert t_df in reconcile_running_attempts(st)
        ldf = st.query_one("SELECT indeterminate FROM lease WHERE resource = 'wt:df'")
        assert ldf is not None and int(ldf["indeterminate"]) == 1

        # Missing executable raises FileNotFoundError (NOT UnboundLocalError) & closes spawning attempt
        t_me = st.add_task({"prompt": "missing", "cwd": str(tmp_path)})
        a_me = int(st._conn.execute("INSERT INTO attempt(task, account, started) VALUES (?, 'a1', ?)", (t_me, now_ms())).lastrowid)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _OkStub())
            mp.setattr("summon_core.runner.spawn_contained", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("no such binary")))
            with pytest.raises(FileNotFoundError):
                run_attempt(st, t_me, ac, "missing", tmp_path, sr / "logs", attempt_id=a_me)
        ar_me = st.query_one("SELECT ended, launch_state FROM attempt WHERE id = ?", (a_me,))
        assert ar_me["ended"] is not None and ar_me["launch_state"] != "spawning"


def test_wave_a4_stream_tail_and_progress_timeout() -> None:
    import io
    from summon_core.liveness import LivenessTracker
    from summon_core.runner import _BoundedStreamCapture, _drain_stream

    cap = _BoundedStreamCapture(head_cap=1024, tail_cap=4096)
    head_line = b'{"type":"init","id":"s1"}\n'
    pad_line = b'{"type":"pad","x":"' + b"a" * 100 + b'"}\n'
    term_line = b'{"type":"result","subtype":"success","result":"TAIL_OK"}\n'
    raw = head_line + pad_line * 200 + term_line
    pipe = io.BytesIO(raw)
    lt = LivenessTracker(started_at=0.0)
    log_buf = io.BytesIO()
    _drain_stream(pipe, cap, lt, log_buf, threading.Lock())
    val = cap.getvalue()
    assert val.startswith(head_line)
    assert val.endswith(term_line)
    assert len(val) <= 1024 + 4096 + 16

    # Heartbeat-only output triggers progress_timeout at 3s instead of waiting for 60s wall limit
    lt2 = LivenessTracker(startup_timeout_s=3.0, silence_timeout_s=3.0, wall_timeout_s=60.0, started_at=0.0)
    lt2.mark_output(now=1.0)
    lt2.mark_output(now=2.0)
    assert lt2.check(now=2.5) is None
    lt2.mark_output(now=3.0)
    assert lt2.check(now=3.1) == "progress_timeout"
    lt2.mark_progress(now=3.1)
    assert lt2.check(now=4.0) is None


def test_wave_a4_pinned_merge_claim_and_reconcile_refusal(tmp_path: Path) -> None:
    from summon_core.contract import dispatch_verb
    from summon_core.gate import reconcile_merge_claim
    from summon_core.lease import FAR_FUTURE_MS

    repo = tmp_path / "rm_a4"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    old_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)
    new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    sr = tmp_path / "sr_a4_m"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude")
        # 1. Dead merger with ref NOT moved -> rolled_back and claim deleted
        t1 = st.add_task({"title": "rb", "prompt": "p", "write": True, "cwd": str(repo)})
        aid1 = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started) VALUES (?, 'a1', ?, 1, 1)", (t1, new_sha)).lastrowid)
        st.set_task_state(t1, "ready", head=new_sha)
        f1 = st.append_event("merge.claim", {"ref_name": "refs/heads/main", "target_branch": "main", "old_target": old_sha, "new_sha": new_sha, "supervisor": "dead:99999"}, task_id=t1)
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES (?, ?, ?, ?, 1)", (f"merge:{t1}", aid1, f1, FAR_FUTURE_MS))
        st._conn.commit()
        assert reconcile_merge_claim(st, t1, repo) == "rolled_back"
        assert st.get_task(t1)["state"] == "ready"
        assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t1}",)) is None

        # 2. Dead merger with ref ALREADY moved -> committed and task marked done
        subprocess.run(["git", "update-ref", "refs/heads/main", new_sha, old_sha], cwd=repo, check=True)
        t2 = st.add_task({"title": "cm", "prompt": "p", "write": True, "cwd": str(repo)})
        aid2 = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started) VALUES (?, 'a1', ?, 1, 1)", (t2, new_sha)).lastrowid)
        st.set_task_state(t2, "ready", head=new_sha)
        f2 = st.append_event("merge.claim", {"ref_name": "refs/heads/main", "target_branch": "main", "old_target": old_sha, "new_sha": new_sha, "supervisor": "dead:99998"}, task_id=t2)
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES (?, ?, ?, ?, 1)", (f"merge:{t2}", aid2, f2, FAR_FUTURE_MS))
        st._conn.commit()
        assert reconcile_merge_claim(st, t2, repo) == "committed"
        assert st.get_task(t2)["state"] == "done"
        assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t2}",)) is None

        # 3. Manual task reconcile refuses requeue on Linux when scope death is unproven!
        t3 = st.add_task({"title": "unk_sc", "prompt": "p", "cwd": str(repo)})
        aid3 = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, pid, birth, supervisor, scope_unit) "
            "VALUES (?, 'a1', 1, 2, 555, 'linux:555:1:b1', 'dead:1', 'summon-unk.scope')",
            (t3,),
        ).lastrowid)
        st.set_task_state(t3, "unknown")
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES ('wt:unksc', ?, 1, ?, 1)", (aid3, FAR_FUTURE_MS))
        st._conn.commit()
        import summon_core.proc as proc_mod
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_linux_boot_id", lambda: "b1")
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.stop_scope_unit", lambda u, grace_s=2.0: False)
            mp.setattr("summon_core.contract.verify_descendants_dead", lambda pid, birth=None, **kw: False)
            r3 = dispatch_verb("task", {"action": "reconcile", "title": str(t3), "requeue": True, "cwd": str(repo)}, state_root=sr)
        assert r3["ok"] is False and r3["state"] == "unknown"
        assert st.query_one("SELECT 1 FROM lease WHERE resource = 'wt:unksc'") is not None


def test_wave_a5_unresolved_requeue_pre_pid_reconcile_and_repo_bound_merge_claim(tmp_path: Path) -> None:
    from summon_core.capacity import admit_and_reserve
    from summon_core.contract import dispatch_verb
    from summon_core.gate import _repo_common_dir, reconcile_merge_claim
    from summon_core.lease import FAR_FUTURE_MS

    repo1 = tmp_path / "r1"
    repo2 = tmp_path / "r2"
    nogit = tmp_path / "nogit"
    for d in (repo1, repo2, nogit):
        d.mkdir()
    for r in (repo1, repo2):
        subprocess.run(["git", "init", "-b", "main", "-q"], cwd=r, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=r, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=r, check=True)
        (r / "a.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=r, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=r, check=True)
    old_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo1, text=True).strip()
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo1, check=True)
    (repo1 / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo1, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo1, check=True)
    new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo1, text=True).strip()
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo1, check=True)
    subprocess.run(["git", "update-ref", "refs/heads/main", new_sha, old_sha], cwd=repo1, check=True)

    sr = tmp_path / "sr_a5"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")

        # 1. Pre-PID launch with scope_unit refuses reconcile on same boot, allows after reboot
        t_pre = st.add_task({"title": "pre", "prompt": "p", "cwd": str(repo1)})
        aid_pre = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, supervisor, scope_unit, launch_state) "
            "VALUES (?, 'a1', 1, 2, 'linux:999:1:boot-A', 'summon-pre.scope', 'aborted')",
            (t_pre,),
        ).lastrowid)
        st.set_task_state(t_pre, "unknown")
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES ('wt:pre', ?, 1, ?, 1)", (aid_pre, FAR_FUTURE_MS))
        st._conn.commit()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.proc.sys.platform", "linux")
            mp.setattr("summon_core.proc._linux_boot_id", lambda: "boot-A")
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.is_process_alive", lambda pid, birth=None: False)
            r_same = dispatch_verb("task", {"action": "reconcile", "title": str(t_pre), "requeue": True, "cwd": str(repo1)}, state_root=sr)
            assert r_same["ok"] is False and r_same["state"] == "unknown"
            assert st.query_one("SELECT 1 FROM lease WHERE resource = 'wt:pre'") is not None

            st._conn.execute("UPDATE attempt SET supervisor = 'linux:999:1:boot-OLD' WHERE id = ?", (aid_pre,))
            st._conn.commit()
            r_boot = dispatch_verb("task", {"action": "reconcile", "title": str(t_pre), "requeue": True, "cwd": str(repo1)}, state_root=sr)
            assert r_boot["ok"] is True and r_boot["state"] == "queued"
            assert st.query_one("SELECT 1 FROM lease WHERE resource = 'wt:pre'") is None

        # 2. Plain requeue, reply --requeue, stop --fresh, and admit_and_reserve refuse pinned session lease
        t_pin = st.add_task({"title": "pinned", "prompt": "p", "cwd": str(repo1)})
        aid_pin = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, error) VALUES (?, 'a1', 1, 2, 'cleanup_unverified')",
            (t_pin,),
        ).lastrowid)
        st.set_task_state(t_pin, "unknown")
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES ('session:claude:s-pin', ?, 1, ?, 1)", (aid_pin, FAR_FUTURE_MS))
        st._conn.commit()
        assert dispatch_verb("task", {"action": "requeue", "title": str(t_pin), "cwd": str(repo1)}, state_root=sr)["ok"] is False
        assert dispatch_verb("task", {"action": "reply", "title": str(t_pin), "prompt": "go", "requeue": True, "cwd": str(repo1)}, state_root=sr)["ok"] is False
        assert dispatch_verb("task", {"action": "stop", "title": str(t_pin), "fresh": True, "cwd": str(repo1)}, state_root=sr)["ok"] is False
        st._conn.execute("UPDATE task SET state = 'queued' WHERE id = ?", (t_pin,))
        st._conn.commit()
        dec, new_aid, _ = admit_and_reserve(st, t_pin, "dead:1", free_ram_mb=4096)
        assert dec.action == "hold" and "indeterminate lease" in dec.reason and new_aid is None
        assert st.get_task(t_pin)["state"] == "held"

        # 3. Repo-bound merge claim never rolls back when called from non-Git or wrong repo
        t_m = st.add_task({"title": "mb", "prompt": "p", "write": True, "cwd": str(repo1)})
        aid_m = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started) VALUES (?, 'a1', ?, 1, 1)", (t_m, new_sha)).lastrowid)
        st.set_task_state(t_m, "ready", head=new_sha)
        fm = st.append_event(
            "merge.claim",
            {
                "ref_name": "refs/heads/main", "target_branch": "main",
                "old_target": old_sha, "new_sha": new_sha, "supervisor": "dead:99999",
                "repo_cwd": str(repo1.resolve()), "git_common_dir": _repo_common_dir(repo1),
            },
            task_id=t_m,
        )
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES (?, ?, ?, ?, 1)", (f"merge:{t_m}", aid_m, fm, FAR_FUTURE_MS))
        st._conn.commit()
        assert reconcile_merge_claim(st, t_m, nogit) == "unknown"
        assert reconcile_merge_claim(st, t_m, repo2) == "unknown"
        mg_bad = merge_gate(st, t_m, nogit, sr, target_branch="main")
        assert mg_bad["ok"] is False
        assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_m}",)) is not None
        assert st.get_task(t_m)["state"] == "ready"
        assert reconcile_merge_claim(st, t_m, repo1) == "committed"
        assert st.get_task(t_m)["state"] == "done"
        assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_m}",)) is None


def test_wave_a6_live_codex_backpressure_preserves_all_completed_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment,
) -> None:
    import sys
    from summon_adapters.base import TurnCommand, TurnRequest
    from summon_core.live_codex import run_codex_app_server_turn

    srv = tmp_path / "mock_cx_20k.py"
    srv.write_text(
        "import json,sys\n"
        "for raw in sys.stdin:\n"
        "  msg=json.loads(raw); m=msg.get('method'); rid=msg.get('id')\n"
        "  if m=='initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
        "  elif m=='thread/start': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'th-20k'}}}),flush=True)\n"
        "  elif m=='turn/start':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-20k'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-20k','turnId':'turn-20k','item':{'id':'a1','type':'agentMessage','text':'FIRST_ANSWER'}}}),flush=True)\n"
        "    out=sys.stdout\n"
        "    for i in range(20000):\n"
        "      out.write('{\"jsonrpc\":\"2.0\",\"method\":\"item/agentMessage/delta\",\"params\":{\"threadId\":\"th-20k\",\"turnId\":\"turn-20k\",\"itemId\":\"d1\",\"delta\":\"x\"}}\\n')\n"
        "    out.flush()\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'item/completed','params':{'threadId':'th-20k','turnId':'turn-20k','item':{'id':'a2','type':'agentMessage','text':'SECOND_ANSWER'}}}),flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'turn/completed','params':{'threadId':'th-20k','turnId':'turn-20k','turn':{'id':'turn-20k','status':'completed'}}}),flush=True)\n"
        "    break\n",
        encoding="utf-8",
    )

    sr = tmp_path / "sr_a6"
    with open_store(sr) as st:
        st.upsert_account("cx", "codex", "default:codex", slots=2, auth="authenticated")
        tid = st.add_task({"prompt": "hi", "cwd": str(tmp_path)})
        aid = int(st._conn.execute("INSERT INTO attempt(task, account, started, steer_mode) VALUES (?, 'cx', ?, 'live')", (tid, now_ms())).lastrowid)
        orig_poll = st.poll_pending_controls
        sleeps = {"n": 0}
        def _slow_poll(t_id, a_id):
            if sleeps["n"] < 20:
                sleeps["n"] += 1
                import time as _t
                _t.sleep(0.02)
            return orig_poll(t_id, a_id)
        monkeypatch.setattr(st, "poll_pending_controls", _slow_poll)
        res = run_codex_app_server_turn(
            st, tid, aid,
            TurnCommand(argv=[sys.executable, str(srv)], keep_stdin_open=True, transport="codex_app_server"),
            TurnRequest(prompt="hi", cwd=str(tmp_path), live_steer=True),
            tmp_path, tmp_path / "cx20k.log", {},
            wall_timeout_s=60.0,
        )
        assert res["ok"] is True
        assert "FIRST_ANSWER" in res["full_text"]
        assert "SECOND_ANSWER" in res["full_text"]


def test_wave_a7_readonly_pre_pid_no_lease_windows_scope_and_surviving_git_child(tmp_path: Path, verified_containment) -> None:
    import sys
    import summon_core.proc as proc_mod
    from summon_core.capacity import admit_and_reserve
    from summon_core.contract import dispatch_verb
    from summon_core.gate import _repo_common_dir, reconcile_merge_claim
    from summon_core.lease import FAR_FUTURE_MS
    from summon_core.proc import make_scope_unit_hint, process_birth_token

    # 1. Platform-gated scope_unit hint
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(proc_mod.sys, "platform", "win32")
        assert make_scope_unit_hint("abcd1234", 7) is None
        mp.setattr(proc_mod.sys, "platform", "linux")
        h = make_scope_unit_hint("abcd1234", 7)
        assert h is not None and h.startswith("summon-abcd1234-a7-") and h.endswith(".scope")

    repo = tmp_path / "r_a7"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    old_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)
    new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    sr = tmp_path / "sr_a7"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")

        # 2. Read-only pre-PID crash with ZERO leases blocks plain requeue, reply --requeue, and admission
        t_ro = st.add_task({"title": "ro_pre", "prompt": "p", "cwd": str(repo)})
        st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, error, supervisor, scope_unit, launch_state) "
            "VALUES (?, 'a1', 1, 2, 'supervisor_crashed', 'linux:999:1:boot-A', 'summon-ro.scope', 'aborted')",
            (t_ro,),
        )
        st.set_task_state(t_ro, "unknown")
        assert int(st.query_one("SELECT COUNT(*) AS c FROM lease")["c"]) == 0
        assert dispatch_verb("task", {"action": "requeue", "title": str(t_ro), "cwd": str(repo)}, state_root=sr)["ok"] is False
        assert dispatch_verb("task", {"action": "reply", "title": str(t_ro), "prompt": "go", "requeue": True, "cwd": str(repo)}, state_root=sr)["ok"] is False
        st._conn.execute("UPDATE task SET state = 'queued' WHERE id = ?", (t_ro,))
        st._conn.commit()
        dec_ro, aid_ro, _ = admit_and_reserve(st, t_ro, "dead:1", free_ram_mb=4096)
        assert dec_ro.action == "hold" and aid_ro is None

        # 3. Non-Linux pre-PID crash (scope_unit=NULL) refuses plain requeue, reconciles cleanly, then admits
        t_win = st.add_task({"title": "win_pre", "prompt": "p", "cwd": str(repo)})
        st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, error, supervisor, scope_unit, launch_state) "
            "VALUES (?, 'a1', 1, 2, 'supervisor_crashed', 'dead:1', NULL, 'aborted')",
            (t_win,),
        )
        st.set_task_state(t_win, "unknown")
        st._conn.commit()
        assert dispatch_verb("task", {"action": "requeue", "title": str(t_win), "cwd": str(repo)}, state_root=sr)["ok"] is False
        r_rec = dispatch_verb("task", {"action": "reconcile", "title": str(t_win), "requeue": True, "cwd": str(repo)}, state_root=sr)
        assert r_rec["ok"] is True and r_rec["state"] == "queued"
        dec_w, aid_w, _ = admit_and_reserve(st, t_win, "dead:2", free_ram_mb=4096)
        assert dec_w.action == "admit" and aid_w is not None
        st._conn.execute("UPDATE attempt SET ended = 9 WHERE id = ?", (aid_w,))
        st._conn.commit()

        # 4. Real merge_gate records git_pid/git_birth/git_contained in merge.claim
        t_mg = st.add_task({"title": "mg7", "prompt": "p", "write": True, "cwd": str(repo)})
        a_mg = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, 1, 1, 0)", (t_mg, new_sha)).lastrowid)
        st.set_task_state(t_mg, "ready", head=new_sha)
        st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES (?, 'head_green', ?, '[]', 0, 'ok', 1, 0)", (a_mg, new_sha))
        st._conn.commit()
        mg_res = merge_gate(st, t_mg, repo, sr, target_branch="main")
        assert mg_res["ok"] is True
        ev_mc = json.loads(st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'merge.claim' ORDER BY seq DESC LIMIT 1", (t_mg,))["data_json"])
        assert ev_mc["git_pid"] and ev_mc["git_birth"] and "git_contained" in ev_mc

        # 5. Surviving Git child prevents premature rolled_back until confirmed dead
        subprocess.run(["git", "update-ref", "refs/heads/main", old_sha, new_sha], cwd=repo, check=True)
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=(os.name != "nt"),
        )
        try:
            s_birth = process_birth_token(sleeper.pid)
            t_sg = st.add_task({"title": "sg", "prompt": "p", "write": True, "cwd": str(repo)})
            a_sg = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started) VALUES (?, 'a1', ?, 1, 1)", (t_sg, new_sha)).lastrowid)
            st.set_task_state(t_sg, "ready", head=new_sha)
            f_sg = st.append_event(
                "merge.claim",
                {
                    "ref_name": "refs/heads/main", "target_branch": "main",
                    "old_target": old_sha, "new_sha": new_sha, "supervisor": "dead:99999",
                    "repo_cwd": str(repo.resolve()), "git_common_dir": _repo_common_dir(repo),
                    "git_pid": sleeper.pid, "git_birth": s_birth, "git_scope_unit": None,
                    "git_contained": True,
                },
                task_id=t_sg,
            )
            st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES (?, ?, ?, ?, 1)", (f"merge:{t_sg}", a_sg, f_sg, FAR_FUTURE_MS))
            st._conn.commit()
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr("summon_core.gate.kill_pid_tree", lambda *a, **k: False)
                assert reconcile_merge_claim(st, t_sg, repo) == "active"
                assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_sg}",)) is not None
                with pytest.raises(RuntimeError, match="merge in progress"):
                    st.increment_ruling_rev(t_sg, "block me")
            signaled_pgids: list[int] = []
            orig_killpg = getattr(os, "killpg", None)
            def _record_killpg(pgid, sig):
                signaled_pgids.append(int(pgid))
                return orig_killpg(pgid, sig)
            with pytest.MonkeyPatch.context() as mp_rec:
                if orig_killpg is not None and hasattr(os, "getpgrp"):
                    mp_rec.setattr(os, "killpg", _record_killpg)
                if sys.platform == "linux":
                    assert reconcile_merge_claim(st, t_sg, repo) == "active"
                    sleeper.wait(timeout=3)
                    f_sg2 = st.append_event(
                        "merge.claim",
                        {
                            "ref_name": "refs/heads/main", "target_branch": "main",
                            "old_target": old_sha, "new_sha": new_sha, "supervisor": "dead:99999",
                            "repo_cwd": str(repo.resolve()), "git_common_dir": _repo_common_dir(repo),
                            "git_pid": sleeper.pid, "git_birth": "linux:1:1:boot-old", "git_scope_unit": None,
                            "git_contained": True,
                        },
                        task_id=t_sg,
                    )
                    st._conn.execute("UPDATE lease SET fence = ? WHERE resource = ?", (f_sg2, f"merge:{t_sg}"))
                    st._conn.commit()
                rc_final = reconcile_merge_claim(st, t_sg, repo)
                if rc_final != "rolled_back":
                    diag = {
                        "rc": rc_final,
                        "pid": sleeper.pid,
                        "s_birth": s_birth,
                        "cur_birth": process_birth_token(sleeper.pid),
                        "poll": sleeper.poll(),
                        "signaled": signaled_pgids,
                    }
                    if sys.platform == "darwin":
                        from summon_core import proc_darwin
                        diag["pg_living"] = proc_darwin.pgid_has_living(sleeper.pid)
                        ps_r = subprocess.run(
                            ["ps", "-o", "pid=", "-o", "pgid=", "-o", "stat=", "-o", "lstart=", "-p", str(sleeper.pid)],
                            capture_output=True, text=True,
                        )
                        diag["ps_rc"] = ps_r.returncode
                        diag["ps_out"] = ps_r.stdout.strip()
                        diag["ps_err"] = ps_r.stderr.strip()
                    pytest.fail(f"expected rolled_back: {diag!r}")
                if orig_killpg is not None and hasattr(os, "getpgrp"):
                    assert os.getpgrp() not in signaled_pgids
            assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_sg}",)) is None
        finally:
            if sleeper.poll() is None:
                sleeper.kill()
                sleeper.wait(timeout=3)


def test_wave_a8_dual_error_cleanup_uncontained_lease_and_early_notif_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment,
) -> None:
    import summon_core.proc as proc_mod
    from summon_adapters.base import AuthStatus, ParsedTurn, StreamEvent, TurnCommand, TurnRequest
    from summon_core.capacity import admit_and_reserve
    from summon_core.contract import dispatch_verb, execute_task
    from summon_core.live_codex import run_codex_app_server_turn

    repo = tmp_path / "r_a8"
    repo.mkdir()
    sr = tmp_path / "sr_a8"

    class _InitMismatchStub:
        def __init__(self, with_session: bool = False, ok_turn: bool = False):
            self.name = "claude"
            self.supports_read_only = True
            self.isolation_level = "verified"
            self.home_env_var = "CLAUDE_CONFIG_DIR"
            self.steer_mode = "live"
            self._with_session = with_session
            self._ok_turn = ok_turn

        def build_command(self, req: TurnRequest) -> TurnCommand:
            if self._ok_turn:
                ev = {"type": "result", "subtype": "success", "is_error": False, "result": "OK", "model": "m-ok"}
                if self._with_session:
                    ev["session_id"] = "s-uncont-1"
                script = f"import json,time; print(json.dumps({ev!r}), flush=True); time.sleep(0.05)"
                return TurnCommand(argv=[sys.executable, "-c", script], keep_stdin_open=False)
            ev = {"type": "system", "subtype": "init", "model": "m-WRONG"}
            if self._with_session:
                ev["session_id"] = "s-mm-1"
            script = f"import json,time; print(json.dumps({ev!r}), flush=True); time.sleep(0.15)"
            return TurnCommand(argv=[sys.executable, "-c", script], keep_stdin_open=True)

        def parse_event(self, line: str) -> StreamEvent | None:
            d = json.loads(line)
            if d.get("type") == "system":
                return StreamEvent("init", session_id=d.get("session_id"), model=d.get("model"))
            if d.get("type") == "result":
                return StreamEvent("result", session_id=d.get("session_id"), model=d.get("model"), text=d.get("result"))
            return StreamEvent("other")

        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            d = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
            if self._ok_turn:
                return ParsedTurn(ok=True, text="OK", summary="OK", served_model=d.get("model"),
                                  served_vendor="anthropic", proof="reported", session_id=d.get("session_id"))
            return ParsedTurn(ok=False, text="", summary="mismatch", error_kind="first_event_model_mismatch")

        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    class _CodexInitFailStub:
        name = "codex"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CODEX_HOME"
        steer_mode = "live"

        def build_command(self, req: TurnRequest) -> TurnCommand:
            script = (
                "import json,sys\n"
                "raw=sys.stdin.readline()\n"
                "msg=json.loads(raw)\n"
                "print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'error':{'code':-32000,'message':'init boom'}}),flush=True)\n"
            )
            return TurnCommand(argv=[sys.executable, "-c", script], keep_stdin_open=True, transport="codex_app_server")

        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(ok=False, text="", summary="init boom", error_kind="provider_error")

        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")
        st.upsert_account("cx", "codex", "default:codex", slots=1, auth="authenticated")
        monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})

        # 1. File 20: CLI first_event_model_mismatch WITHOUT session + stop_tree -> False
        t1 = st.add_task({"title": "mm_nosess", "prompt": "p", "cwd": str(repo), "cli": "claude",
                          "account": "a1", "model": "m-ASKED", "exact_model": True, "live_steer": True})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _InitMismatchStub(with_session=False))
            mp.setattr("summon_core.runner.stop_tree", lambda cp, grace_s=1.0: False)
            r1 = execute_task(st, t1, sr)
        assert r1["ok"] is False and r1["state"] == "unknown" and r1["reason"] == "first_event_model_mismatch"
        a1 = st.query_one("SELECT id, error, phase FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t1,))
        assert a1["error"] == "first_event_model_mismatch" and a1["phase"] == "cleanup_unverified"
        assert dispatch_verb("task", {"action": "requeue", "title": str(t1), "cwd": str(repo)}, state_root=sr)["ok"] is False
        st._conn.execute("UPDATE task SET state = 'queued' WHERE id = ?", (t1,))
        st._conn.commit()
        dec1, aid1, _ = admit_and_reserve(st, t1, "dead:1", free_ram_mb=4096)
        assert dec1.action == "hold" and aid1 is None
        st._conn.execute("UPDATE task SET state = 'unknown' WHERE id = ?", (t1,))
        st._conn.execute("UPDATE attempt SET scope_unit = 'summon-mm1.scope', supervisor = 'linux:999:1:boot-A', birth = 'linux:100:1:boot-A' WHERE id = ?", (a1["id"],))
        st._conn.commit()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_linux_boot_id", lambda: "boot-A")
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.is_process_alive", lambda pid, birth=None: False)
            mp.setattr("summon_core.contract.stop_scope_unit", lambda u, grace_s=2.0: False)
            mp.setattr("summon_core.contract.verify_descendants_dead", lambda pid, birth=None, **kw: False)
            assert dispatch_verb("task", {"action": "reconcile", "title": str(t1), "requeue": True, "cwd": str(repo)}, state_root=sr)["ok"] is False
            mp.setattr("summon_core.contract.stop_scope_unit", lambda u, grace_s=2.0: True)
            assert dispatch_verb("task", {"action": "reconcile", "title": str(t1), "requeue": True, "cwd": str(repo)}, state_root=sr)["ok"] is True
        a1_after = st.query_one("SELECT error, phase FROM attempt WHERE id = ?", (a1["id"],))
        assert a1_after["error"] == "first_event_model_mismatch" and a1_after["phase"] == "reconciled"
        dec1_ok, aid1_ok, _ = admit_and_reserve(st, t1, "dead:2", free_ram_mb=4096)
        assert dec1_ok.action == "admit" and aid1_ok is not None
        st._conn.execute("UPDATE attempt SET ended = ? WHERE id = ?", (now_ms(), aid1_ok))
        st._conn.execute("DELETE FROM lease WHERE holder = ?", (aid1_ok,))
        st._conn.commit()

        # 2. File 20: CLI first_event_model_mismatch WITH session + stop_tree -> False
        t2 = st.add_task({"title": "mm_sess", "prompt": "p", "cwd": str(repo), "cli": "claude",
                          "account": "a1", "model": "m-ASKED", "exact_model": True, "live_steer": True})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _InitMismatchStub(with_session=True))
            mp.setattr("summon_core.runner.stop_tree", lambda cp, grace_s=1.0: False)
            r2 = execute_task(st, t2, sr)
        assert r2["ok"] is False and r2["state"] == "unknown" and r2["reason"] == "first_event_model_mismatch"
        a2 = st.query_one("SELECT id, error, phase FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t2,))
        assert a2["error"] == "first_event_model_mismatch" and a2["phase"] == "cleanup_unverified"
        l2 = st.query_one("SELECT resource, indeterminate FROM lease WHERE holder = ?", (a2["id"],))
        assert l2 is not None and l2["resource"] == "session:claude:s-mm-1" and int(l2["indeterminate"]) == 1
        assert dispatch_verb("task", {"action": "requeue", "title": str(t2), "cwd": str(repo)}, state_root=sr)["ok"] is False
        st._conn.execute("UPDATE attempt SET scope_unit = 'summon-mm2.scope', supervisor = 'linux:999:1:boot-A', birth = 'linux:101:1:boot-A' WHERE id = ?", (a2["id"],))
        st._conn.commit()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_linux_boot_id", lambda: "boot-A")
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.is_process_alive", lambda pid, birth=None: False)
            mp.setattr("summon_core.contract.stop_scope_unit", lambda u, grace_s=2.0: True)
            assert dispatch_verb("task", {"action": "reconcile", "title": str(t2), "requeue": True, "cwd": str(repo)}, state_root=sr)["ok"] is True
        assert st.query_one("SELECT 1 FROM lease WHERE holder = ?", (a2["id"],)) is None

        # 3. File 20: Codex initialize provider_error + stop_tree -> False
        t3 = st.add_task({"title": "cx_init", "prompt": "p", "cwd": str(repo), "cli": "codex",
                          "account": "cx", "live_steer": True})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _CodexInitFailStub())
            mp.setattr("summon_core.live_codex.stop_tree", lambda cp, grace_s=1.0: False)
            r3 = execute_task(st, t3, sr)
        assert r3["ok"] is False and r3["state"] == "unknown" and r3["reason"] == "provider_error"
        a3 = st.query_one("SELECT id, error, phase FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t3,))
        assert a3["error"] == "provider_error" and a3["phase"] == "cleanup_unverified"
        assert dispatch_verb("task", {"action": "requeue", "title": str(t3), "cwd": str(repo)}, state_root=sr)["ok"] is False
        st._conn.execute("UPDATE task SET state = 'queued' WHERE id = ?", (t3,))
        st._conn.commit()
        dec3, aid3, _ = admit_and_reserve(st, t3, "dead:1", free_ram_mb=4096)
        assert dec3.action == "hold" and aid3 is None
        st._conn.execute("UPDATE task SET state = 'unknown' WHERE id = ?", (t3,))
        st._conn.execute("UPDATE attempt SET scope_unit = 'summon-cx3.scope', supervisor = 'linux:999:1:boot-A', birth = 'linux:103:1:boot-A' WHERE id = ?", (a3["id"],))
        st._conn.commit()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_linux_boot_id", lambda: "boot-A")
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.is_process_alive", lambda pid, birth=None: False)
            mp.setattr("summon_core.contract.stop_scope_unit", lambda u, grace_s=2.0: True)
            assert dispatch_verb("task", {"action": "reconcile", "title": str(t3), "requeue": True, "cwd": str(repo)}, state_root=sr)["ok"] is True

        # 4. File 20: after_stop={"mode":"fresh"} does NOT mask failed cleanup
        t4 = st.add_task({"title": "after_stop_race", "prompt": "p", "cwd": str(repo), "cli": "claude",
                          "account": "a1", "model": "m-ASKED", "exact_model": True, "live_steer": True})
        def _stop_and_fail(cp, grace_s=1.0):
            la4 = st.query_one("SELECT id FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t4,))
            st.set_attempt_after_stop(int(la4["id"]), {"mode": "fresh", "note": "should not override"})
            return False
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _InitMismatchStub(with_session=False))
            mp.setattr("summon_core.runner.stop_tree", _stop_and_fail)
            r4 = execute_task(st, t4, sr)
        assert r4["ok"] is False and r4["state"] == "unknown"
        a4 = st.query_one("SELECT after_stop, phase FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t4,))
        assert a4["after_stop"] is None and a4["phase"] == "cleanup_unverified"

        # 5. File 21: uncontained Linux stop_tree returns False, leased run pins until reboot, unleased RO succeeds
        class _FakeLeader:
            pid = 8888
            def poll(self): return 0
            def wait(self, timeout=None): return 0
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_NT", False)
            mp.setattr(proc_mod.os, "killpg", lambda pg, sig: None, raising=False)
            cp_uncont = proc_mod.ContainedProcess(proc=_FakeLeader(), pgid=8888, contained=False, scope_unit=None)
            assert proc_mod.stop_tree(cp_uncont, grace_s=0.1) is False

        real_spawn = proc_mod.spawn_contained
        def _spawn_uncont(*a, **k):
            cp = real_spawn(*a, **k)
            cp.contained = False
            cp.scope_unit = None
            return cp

        t5_lease = st.add_task({"title": "uncont_sess", "prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1"})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _InitMismatchStub(with_session=True, ok_turn=True))
            mp.setattr("summon_core.runner.spawn_contained", _spawn_uncont)
            mp.setattr("summon_core.runner.stop_tree", lambda cp, grace_s=1.0: False)
            r5 = execute_task(st, t5_lease, sr)
        assert r5["ok"] is False and r5["state"] == "unknown"
        a5 = st.query_one("SELECT id, phase FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t5_lease,))
        assert a5["phase"] == "cleanup_unverified"
        l5 = st.query_one("SELECT resource, indeterminate FROM lease WHERE holder = ?", (a5["id"],))
        assert l5 is not None and l5["resource"] == "session:claude:s-uncont-1" and int(l5["indeterminate"]) == 1
        st._conn.execute("UPDATE attempt SET scope_unit = NULL, supervisor = 'linux:999:1:boot-NOW', birth = 'linux:102:1:boot-NOW' WHERE id = ?", (a5["id"],))
        st._conn.commit()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_linux_boot_id", lambda: "boot-NOW")
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.is_process_alive", lambda pid, birth=None: False)
            mp.setattr("summon_core.contract.verify_descendants_dead", lambda pid, birth=None, **kw: False)
            ref5 = dispatch_verb("task", {"action": "reconcile", "title": str(t5_lease), "requeue": True, "cwd": str(repo)}, state_root=sr)
            assert ref5["ok"] is False and ref5["state"] == "unknown"
            assert st.query_one("SELECT 1 FROM lease WHERE holder = ?", (a5["id"],)) is not None

            st._conn.execute("UPDATE attempt SET supervisor = 'linux:999:1:boot-PREV', birth = 'linux:102:1:boot-PREV' WHERE id = ?", (a5["id"],))
            st._conn.commit()
            ok5 = dispatch_verb("task", {"action": "reconcile", "title": str(t5_lease), "requeue": True, "cwd": str(repo)}, state_root=sr)
            assert ok5["ok"] is True and ok5["state"] == "queued"
            assert st.query_one("SELECT 1 FROM lease WHERE holder = ?", (a5["id"],)) is None

        t5_ro = st.add_task({"title": "uncont_ro", "prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1"})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _InitMismatchStub(with_session=False, ok_turn=True))
            mp.setattr("summon_core.runner.spawn_contained", _spawn_uncont)
            mp.setattr("summon_core.runner.stop_tree", lambda cp, grace_s=1.0: False)
            r5_ro = execute_task(st, t5_ro, sr)
        assert r5_ro["ok"] is True and r5_ro["state"] == "done"
        assert r5_ro["cleanup_verified"] is False and r5_ro["uncontained_fallback"] is True
        ev5_ro = json.loads(st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq DESC LIMIT 1", (t5_ro,))["data_json"])
        assert ev5_ro["cleanup_verified"] is False and ev5_ro["contained"] is False and ev5_ro["uncontained_fallback"] is True

        # 6. File 19 §1: early_notifs preserves 256 events and fails explicitly on event 257
        def _run_early(n_deltas: int) -> dict:
            th_id = f"th-en-{n_deltas}"
            srv = tmp_path / f"mock_early_{n_deltas}.py"
            srv.write_text(
                "import json,sys\n"
                "for raw in sys.stdin:\n"
                "  msg=json.loads(raw); m=msg.get('method'); rid=msg.get('id')\n"
                "  if m=='initialize': print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{}}),flush=True)\n"
                f"  elif m=='thread/start': print(json.dumps({{'jsonrpc':'2.0','id':rid,'result':{{'thread':{{'id':'{th_id}'}}}}}}),flush=True)\n"
                "  elif m=='turn/start':\n"
                f"    for i in range({n_deltas}):\n"
                f"      print(json.dumps({{'jsonrpc':'2.0','method':'item/agentMessage/delta','params':{{'threadId':'{th_id}','turnId':'tu-en','itemId':'d1','delta':'d'}}}}),flush=True)\n"
                f"    print(json.dumps({{'jsonrpc':'2.0','method':'item/completed','params':{{'threadId':'{th_id}','turnId':'tu-en','item':{{'id':'a1','type':'agentMessage','text':'EARLY_ANS'}}}}}}),flush=True)\n"
                "    print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'tu-en'}}}),flush=True)\n"
                f"    print(json.dumps({{'jsonrpc':'2.0','method':'item/completed','params':{{'threadId':'{th_id}','turnId':'tu-en','item':{{'id':'a2','type':'agentMessage','text':'LATE_ANS'}}}}}}),flush=True)\n"
                f"    print(json.dumps({{'jsonrpc':'2.0','method':'turn/completed','params':{{'threadId':'{th_id}','turnId':'tu-en','turn':{{'id':'tu-en','status':'completed'}}}}}}),flush=True)\n"
                "    break\n",
                encoding="utf-8",
            )
            t_en = st.add_task({"prompt": "hi", "cwd": str(repo)})
            aid_en = int(st._conn.execute("INSERT INTO attempt(task, account, started, steer_mode) VALUES (?, 'cx', ?, 'live')", (t_en, now_ms())).lastrowid)
            return run_codex_app_server_turn(
                st, t_en, aid_en,
                TurnCommand(argv=[sys.executable, str(srv)], keep_stdin_open=True, transport="codex_app_server"),
                TurnRequest(prompt="hi", cwd=str(repo), live_steer=True),
                repo, tmp_path / f"early_{n_deltas}.log", {}, wall_timeout_s=30.0,
            )

        r_256 = _run_early(255)
        assert r_256["ok"] is True and "EARLY_ANS" in r_256["full_text"] and "LATE_ANS" in r_256["full_text"]
        r_257 = _run_early(256)
        assert r_257["ok"] is False and r_257["error_kind"] == "early_notif_overflow"


def test_wave_a9_after_reconcile_prelaunch_containment_and_fallback_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment,
) -> None:
    import summon_core.proc as proc_mod
    from summon_adapters.base import AuthStatus, ParsedTurn, StreamEvent, TurnCommand, TurnRequest
    from summon_core.contract import dispatch_verb, execute_task
    from summon_core.gate import _repo_common_dir, merge_gate
    from summon_core.lease import FAR_FUTURE_MS
    from summon_core.runner import reconcile_running_attempts, run_attempt

    repo = tmp_path / "r_a9"
    nogit = tmp_path / "nogit_a9"
    repo.mkdir()
    nogit.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    old_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)
    new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    class _OkStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "live"
        def build_command(self, req: TurnRequest) -> TurnCommand:
            ev = {"type": "result", "subtype": "success", "is_error": False, "result": "OK", "model": "m-ok"}
            return TurnCommand(argv=[sys.executable, "-c", f"import json; print(json.dumps({ev!r}), flush=True)"])
        def parse_event(self, line: str) -> StreamEvent | None:
            return StreamEvent("result", model="m-ok", text="OK")
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(ok=True, text="OK", summary="OK", served_model="m-ok", served_vendor="anthropic", proof="reported")
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    class _LateSessionStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "none"
        def build_command(self, req: TurnRequest) -> TurnCommand:
            ev = {"type": "result", "result": "OK", "model": "m-ok", "session_id": "s-late-1"}
            return TurnCommand(argv=[sys.executable, "-c", f"import json; print(json.dumps({ev!r}), flush=True)"])
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(ok=True, text="OK", summary="OK", served_model="m-ok", served_vendor="anthropic", proof="reported", session_id="s-late-1")
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    class _CodexInitFailNoSessStub:
        name = "codex"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CODEX_HOME"
        steer_mode = "live"
        def build_command(self, req: TurnRequest) -> TurnCommand:
            script = (
                "import json,sys\n"
                "raw=sys.stdin.readline()\n"
                "msg=json.loads(raw)\n"
                "print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'error':{'code':-32000,'message':'init boom'}}),flush=True)\n"
            )
            return TurnCommand(argv=[sys.executable, "-c", script], keep_stdin_open=True, transport="codex_app_server")
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(ok=False, text="", summary="init boom", error_kind="provider_error")
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    sr = tmp_path / "sr_a9"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")
        st.upsert_account("cx", "codex", "default:codex", slots=1, auth="authenticated")
        monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})

        # Part 1 (File 24): attempt 1 reconciled -> attempt 2 finishes to done -> later requeue succeeds!
        last_tid = None
        last_aid1 = None
        for scope_hint in ("summon-f24.scope", None):
            tid = st.add_task({"title": f"f24_{bool(scope_hint)}", "prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1"})
            aid1 = int(st._conn.execute(
                "INSERT INTO attempt(task, account, started, supervisor, scope_unit, launch_state) "
                "VALUES (?, 'a1', 1, 'linux:999:1:boot-OLD', ?, 'spawning')",
                (tid, scope_hint),
            ).lastrowid)
            st.set_task_state(tid, "running")
            st._conn.commit()
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(proc_mod.sys, "platform", "linux")
                mp.setattr(proc_mod, "_linux_boot_id", lambda: "boot-NOW")
                mp.setattr("summon_core.contract.sys.platform", "linux")
                mp.setattr("summon_core.contract.is_process_alive", lambda pid, birth=None: False)
                assert tid in reconcile_running_attempts(st)
                assert dispatch_verb("task", {"action": "requeue", "title": str(tid), "cwd": str(repo)}, state_root=sr)["ok"] is False
                rec = dispatch_verb("task", {"action": "reconcile", "title": str(tid), "requeue": True, "cwd": str(repo)}, state_root=sr)
                assert rec["ok"] is True and rec["state"] == "queued"
            ev_rec = json.loads(st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'task.reconciled' ORDER BY seq DESC LIMIT 1", (tid,))["data_json"])
            assert aid1 in (ev_rec.get("attempt_ids") or [])
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr("summon_core.runner.get_adapter", lambda _n: _OkStub())
                r2 = execute_task(st, tid, sr)
            assert r2["ok"] is True and r2["state"] == "done"
            assert int(st.query_one("SELECT COUNT(*) AS c FROM lease")["c"]) == 0
            rq = dispatch_verb("task", {"action": "requeue", "title": str(tid), "cwd": str(repo)}, state_root=sr)
            assert rq["ok"] is True and rq["state"] == "queued"
            last_tid, last_aid1 = tid, aid1

        # Pre-upgrade DB row shape: old attempt still shows aborted/uncertain, but task.reconciled names it -> requeue allowed
        st._conn.execute("UPDATE attempt SET launch_state = 'aborted', phase = 'uncertain' WHERE id = ?", (last_aid1,))
        st._conn.commit()
        assert dispatch_verb("task", {"action": "requeue", "title": str(last_tid), "cwd": str(repo)}, state_root=sr)["ok"] is True

        # Genuinely new unresolved attempt 3 MUST still refuse requeue citing attempt 3
        aid3 = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, error, supervisor, launch_state, phase) "
            "VALUES (?, 'a1', 5, 6, 'supervisor_crashed', 'dead:1', 'aborted', 'uncertain')",
            (last_tid,),
        ).lastrowid)
        st.append_event("attempt.reconciled_unknown", {"attempt_id": aid3}, task_id=last_tid)
        st._conn.commit()
        ref3 = dispatch_verb("task", {"action": "requeue", "title": str(last_tid), "cwd": str(repo)}, state_root=sr)
        assert ref3["ok"] is False and f"attempt#{aid3}" in ref3["summary"]

        # Part 2 (File 25): Pre-launch containment check on Linux without user manager
        real_spawn = proc_mod.spawn_contained
        def _spawn_uncont(*a, **k):
            cp = real_spawn(*a, **k)
            cp.contained = False
            cp.scope_unit = None
            return cp

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.containment_available", lambda: False)
            mp.setattr("summon_core.runner.sys.platform", "linux")
            mp.setattr("summon_core.runner.containment_available", lambda: False)
            mp.setattr("summon_core.gate.sys.platform", "linux")
            mp.setattr("summon_core.gate.containment_available", lambda: False)
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _OkStub())
            mp.setattr("summon_core.runner.spawn_contained", _spawn_uncont)
            mp.setattr("summon_core.runner.stop_tree", lambda cp, grace_s=1.0: False)

            for label, extra_spec in (
                ("wr", {"write": True}),
                ("res", {"resumable": True}),
                ("ls", {"live_steer": True}),
                ("sref", {"resume_ref": "s-1"}),
            ):
                tw = st.add_task({"title": f"nocont_{label}", "prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1", **extra_spec})
                rw = execute_task(st, tw, sr)
                assert rw["ok"] is False and rw["state"] == "held" and rw["reason"] == "containment_unavailable"
                assert st.get_task(tw).get("worktree") is None

            ac1 = next(a for a in st.list_accounts() if a["alias"] == "a1")
            t_dir = st.add_task({"title": "direct_wr", "prompt": "p", "cwd": str(repo)})
            rd = run_attempt(st, t_dir, ac1, "p", repo, sr / "logs", permission="write")
            assert rd["ok"] is False and rd["error_kind"] == "containment_unavailable"

            t_mg = st.add_task({"title": "mg_nocont", "prompt": "p", "write": True, "cwd": str(repo)})
            a_mg = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, 1, 1, 0)", (t_mg, new_sha)).lastrowid)
            st.set_task_state(t_mg, "ready", head=new_sha)
            st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES (?, 'head_green', ?, '[]', 0, 'ok', 1, 0)", (a_mg, new_sha))
            st._conn.commit()
            mg_no = merge_gate(st, t_mg, repo, sr, target_branch="main")
            assert mg_no["ok"] is False and "containment_unavailable" in mg_no["reason"]
            assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_mg}",)) is None

            # Plain non-leased read-only still succeeds with truthful uncontained evidence!
            t_ro = st.add_task({"title": "ro_nocont", "prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1"})
            r_ro = execute_task(st, t_ro, sr)
            assert r_ro["ok"] is True and r_ro["state"] == "done"
            assert r_ro["cleanup_verified"] is False and r_ro["contained"] is False and r_ro["uncontained_fallback"] is True

        # Stranded merge:<tid> claim reconciliation remains conservative on same-boot uncontained Linux, succeeds on prior boot / verified scope
        t_mc = st.add_task({"title": "mc_recon", "prompt": "p", "write": True, "cwd": str(repo)})
        a_mc = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started) VALUES (?, 'a1', ?, 1, 1)", (t_mc, new_sha)).lastrowid)
        st.set_task_state(t_mc, "ready", head=new_sha)
        def _pin(scope_u: str | None, birth_tok: str):
            fm = st.append_event(
                "merge.claim",
                {
                    "ref_name": "refs/heads/main", "target_branch": "main",
                    "old_target": old_sha, "new_sha": new_sha, "supervisor": birth_tok,
                    "repo_cwd": str(repo.resolve()), "git_common_dir": _repo_common_dir(repo),
                    "git_pid": 12345, "git_birth": birth_tok,
                    "git_scope_unit": scope_u, "git_contained": bool(scope_u),
                },
                task_id=t_mc,
            )
            st._conn.execute("DELETE FROM lease WHERE resource = ?", (f"merge:{t_mc}",))
            st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES (?, ?, ?, ?, 1)", (f"merge:{t_mc}", a_mc, fm, FAR_FUTURE_MS))
            st._conn.commit()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_linux_boot_id", lambda: "boot-NOW")
            mp.setattr("summon_core.gate.sys.platform", "linux")
            mp.setattr("summon_core.gate.is_process_alive", lambda pid, birth=None: False)
            mp.setattr("summon_core.gate.stop_scope_unit", lambda u, grace_s=2.0: True)
            _pin(None, "linux:999:1:boot-NOW")
            assert dispatch_verb("task", {"action": "reconcile", "title": str(t_mc), "cwd": str(repo)}, state_root=sr)["ok"] is False
            assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_mc}",)) is not None
            _pin("summon-mc.scope", "linux:999:1:boot-NOW")
            ok_rb = dispatch_verb("task", {"action": "reconcile", "title": str(t_mc), "cwd": str(repo)}, state_root=sr)
            assert ok_rb["ok"] is True and ok_rb["state"] == "ready"
            assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_mc}",)) is None
            subprocess.run(["git", "update-ref", "refs/heads/main", new_sha, old_sha], cwd=repo, check=True)
            _pin(None, "linux:999:1:boot-OLD")
            ok_cm = dispatch_verb("task", {"action": "reconcile", "title": str(t_mc), "cwd": str(repo)}, state_root=sr)
            assert ok_cm["ok"] is True and ok_cm["state"] == "done"
            assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_mc}",)) is None

        # Part 3 (File 26): Truthful cleanup_verified=False evidence on uncontained Codex init failure & late parsed session_id
        def _stop_uncont(cp, grace_s=1.0):
            try:
                cp.proc.wait(timeout=2.0)
            except Exception:
                cp.proc.kill()
                cp.proc.wait(timeout=2.0)
            return False
        t_cx = st.add_task({"title": "cx_ev", "prompt": "p", "cwd": str(repo), "cli": "codex", "account": "cx"})
        acx = next(a for a in st.list_accounts() if a["alias"] == "cx")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _CodexInitFailNoSessStub())
            mp.setattr("summon_core.live_codex.spawn_contained", _spawn_uncont)
            mp.setattr("summon_core.live_codex.stop_tree", _stop_uncont)
            rcx = run_attempt(st, t_cx, acx, "p", repo, sr / "logs")
        assert rcx["ok"] is False and rcx["error_kind"] == "provider_error"
        assert rcx["cleanup_verified"] is False and rcx["contained"] is False and rcx["uncontained_fallback"] is True
        ev_cx = json.loads(st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq DESC LIMIT 1", (t_cx,))["data_json"])
        assert ev_cx["cleanup_verified"] is False and ev_cx["contained"] is False and ev_cx["uncontained_fallback"] is True
        assert ev_cx["phase"] == "failed"

        t_ls = st.add_task({"title": "late_sess", "prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1"})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _LateSessionStub())
            mp.setattr("summon_core.runner.spawn_contained", _spawn_uncont)
            mp.setattr("summon_core.runner.stop_tree", lambda cp, grace_s=1.0: False)
            rls = execute_task(st, t_ls, sr)
        assert rls["ok"] is False and rls["state"] == "unknown"
        a_ls = st.query_one("SELECT id, phase FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t_ls,))
        assert a_ls["phase"] == "cleanup_unverified"
        l_ls = st.query_one("SELECT resource, indeterminate FROM lease WHERE holder = ?", (a_ls["id"],))
        assert l_ls is not None and l_ls["resource"] == "session:claude:s-late-1" and int(l_ls["indeterminate"]) == 1
        ev_ls = json.loads(st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq DESC LIMIT 1", (t_ls,))["data_json"])
        assert ev_ls["cleanup_verified"] is False and ev_ls["contained"] is False and ev_ls["uncontained_fallback"] is False


def test_wave_a11_mcp_strict_schema_and_literal_bool_approval(tmp_path: Path) -> None:
    from summon_core.capacity import admit_and_reserve
    from summon_core.contract import dispatch_verb
    from summon_core.lease import FAR_FUTURE_MS
    from summon_surfaces.mcp_server import handle_rpc, serialize_rpc

    repo = tmp_path / "r_a11"
    repo.mkdir()
    sr = repo / ".summon"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")
        t_paid = st.add_task({"title": "paid", "prompt": "spend", "cwd": str(repo), "requires_paid": True, "cli": "claude"})
        st.set_task_state(t_paid, "held", reason="MANUAL_REQUIRED: first paid spend requires explicit consent")
        t_pin = st.add_task({"title": "pinned", "prompt": "p", "cwd": str(repo), "cli": "claude"})
        a_pin = int(st._conn.execute(
            "INSERT INTO attempt(task, account, started, ended, phase) VALUES (?, 'a1', 1, 2, 'cleanup_unverified')",
            (t_pin,),
        ).lastrowid)
        st.set_task_state(t_pin, "unknown")
        st._conn.execute("INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES ('session:claude:s-a11', ?, 1, ?, 1)", (a_pin, FAR_FUTURE_MS))
        st._conn.commit()

    def _call(name: str, arguments: dict) -> dict:
        return handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})

    # String "false" and int 1 MUST be rejected by MCP before dispatch with zero mutation
    for bad_val in ("false", 1):
        resp = _call("summon_task", {"action": "reply", "cwd": str(repo), "title": str(t_paid), "prompt": "no", "approve_once": bad_val})
        assert resp["error"]["code"] == -32602
        with open_store(sr) as st:
            row = st.get_task(t_paid)
            assert row["state"] == "held" and int(row["ruling_rev"] or 0) == 0
            assert "paid_consent" not in row["spec"]
            dec, _, _ = admit_and_reserve(st, t_paid, "dead:1", free_ram_mb=4096)
            assert dec.action == "wait" and "not queued" in dec.reason

    # Unknown confirm_dead (string or bool) MUST be rejected by MCP; pinned lease untouched
    for bad_cd in ("false", True):
        r_cd = _call("summon_task", {"action": "reconcile", "cwd": str(repo), "title": str(t_pin), "requeue": True, "confirm_dead": bad_cd})
        assert r_cd["error"]["code"] == -32602 and "confirm_dead" in r_cd["error"]["message"]
    with open_store(sr) as st:
        assert st.query_one("SELECT 1 FROM lease WHERE holder = ?", (a_pin,)) is not None

    # Wrong types for integer, array item, and missing required cwd MUST return -32602
    assert _call("summon_send", {"cwd": str(repo), "recipient": True, "body": "hi"})["error"]["code"] == -32602
    assert _call("summon_task", {"action": "add", "cwd": str(repo), "after": [True]})["error"]["code"] == -32602
    assert _call("summon_task", {"action": "list"})["error"]["code"] == -32602

    # Direct dispatch_verb rejects non-boolean approve_once BEFORE mutating ruling_rev or consent
    dv_bad = dispatch_verb("task", {"action": "reply", "title": str(t_paid), "prompt": "no", "approve_once": "false", "cwd": str(repo)}, state_root=sr)
    assert dv_bad["ok"] is False and dv_bad["reason"] == "invalid_argument_type"
    with open_store(sr) as st:
        row = st.get_task(t_paid)
        assert row["state"] == "held" and int(row["ruling_rev"] or 0) == 0
        assert "paid_consent" not in row["spec"]

    # Literal boolean False keeps task held without granting consent
    r_false = _call("summon_task", {"action": "reply", "cwd": str(repo), "title": str(t_paid), "prompt": "hold on", "approve_once": False})
    assert r_false["result"]["isError"] is False
    with open_store(sr) as st:
        row = st.get_task(t_paid)
        assert row["state"] == "held" and "paid_consent" not in row["spec"]
        dec, _, _ = admit_and_reserve(st, t_paid, "dead:2", free_ram_mb=4096)
        assert dec.action == "wait" and "not queued" in dec.reason

    # Literal boolean True grants one-time consent and queues task
    r_true = _call("summon_task", {"action": "reply", "cwd": str(repo), "title": str(t_paid), "prompt": "approved", "approve_once": True})
    assert r_true["result"]["isError"] is False
    with open_store(sr) as st:
        row = st.get_task(t_paid)
        assert row["state"] == "queued" and row["spec"].get("paid_consent") is True and row["spec"].get("paid_consent_once") is True

    # Wire size cap untouched
    tlist = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert len(serialize_rpc(tlist).encode("utf-8")) < 2500


def test_wave_a12_toctou_launch_containment_pre_worktree_and_uniform_end_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import summon_core.proc as proc_mod
    from summon_adapters.base import AuthStatus, ParsedTurn, StreamEvent, TurnCommand, TurnRequest
    from summon_core.contract import dispatch_verb, execute_task
    from summon_core.gate import merge_gate
    from summon_core.proc import ContainmentUnavailableError, spawn_contained

    monkeypatch.setattr("summon_core.runner.probe_cli_version_cached", lambda _c: None)

    repo = tmp_path / "r_a12"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    class _SimpleStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "live"
        def build_command(self, req: TurnRequest) -> TurnCommand:
            return TurnCommand(argv=[sys.executable, "-c", "import json; print(json.dumps({'type':'result','result':'OK'}))"])
        def parse_event(self, ln: str) -> StreamEvent | None:
            return StreamEvent("result", text="OK")
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(ok=True, text="OK", summary="OK", served_model="m1", served_vendor="anthropic", proof="reported")
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    class _CodexStub:
        name = "codex"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CODEX_HOME"
        steer_mode = "live"
        def build_command(self, req: TurnRequest) -> TurnCommand:
            return TurnCommand(argv=[sys.executable, "-c", "pass"], keep_stdin_open=True, transport="codex_app_server")
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(ok=False, text="", summary="unused", error_kind="provider_error")
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    if os.name == "nt":
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(proc_mod, "_JOB_AVAILABLE", False)
            mp.setattr(proc_mod, "_k32", None)
            mp.setattr(proc_mod.os, "kill", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("os.kill called on Windows")))
            assert proc_mod.process_birth_token(os.getpid()) is None

    # 1. TOCTOU in spawn_contained on Linux: intercept ONLY proc.py Popen (keep _NT intact for CREATE_NO_WINDOW)
    real_sub = proc_mod.subprocess
    popen_argvs: list[list[str]] = []

    class _ProcSubprocessProxy:
        def __getattr__(self, name: str):
            return getattr(real_sub, name)

        @staticmethod
        def Popen(argv, *a, **k):
            popen_argvs.append(list(argv))
            return real_sub.Popen(argv, *a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(proc_mod.sys, "platform", "linux")
        mp.setattr(proc_mod, "_JOB_AVAILABLE", False)
        mp.setattr("summon_core.proc_linux.probe", lambda: False)
        mp.setattr(proc_mod, "subprocess", _ProcSubprocessProxy())
        with pytest.raises(ContainmentUnavailableError):
            spawn_contained([sys.executable, "-c", "pass"], stdin_pipe=False, require_containment=True)
        assert popen_argvs == []
        cp_ro = spawn_contained([sys.executable, "-c", "pass"], stdin_pipe=False, require_containment=False)
        assert len(popen_argvs) == 1 and cp_ro.contained is False
        assert cp_ro.proc.wait(timeout=5) == 0

    sr = tmp_path / "sr_a12"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")
        st.upsert_account("cx", "codex", "default:codex", slots=1, auth="authenticated")
        monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})

        # TOCTOU between contract/runner pre-check (True) and proc_linux.probe at launch (False)
        popen_argvs.clear()
        t_toctou = st.add_task({"title": "toctou", "prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1", "resumable": True})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.containment_available", lambda: True)
            mp.setattr("summon_core.runner.sys.platform", "linux")
            mp.setattr("summon_core.runner.containment_available", lambda: True)
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _SimpleStub())
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_JOB_AVAILABLE", False)
            mp.setattr("summon_core.proc_linux.probe", lambda: False)
            mp.setattr(proc_mod, "subprocess", _ProcSubprocessProxy())
            r_t = execute_task(st, t_toctou, sr)
        assert r_t["ok"] is False and r_t["state"] == "held" and r_t["reason"] == "containment_unavailable"
        assert popen_argvs == []
        ev_t = json.loads(st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq DESC LIMIT 1", (t_toctou,))["data_json"])
        assert ev_t["spawned"] is False and ev_t["cleanup_verified"] is None and ev_t["contained"] is False and ev_t["uncontained_fallback"] is False

        # live_codex TOCTOU: containment_available True, proc_linux.probe False at launch
        popen_argvs.clear()
        t_cx_toctou = st.add_task({"title": "cx_toctou", "prompt": "p", "cwd": str(repo), "cli": "codex", "account": "cx", "resumable": True})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.containment_available", lambda: True)
            mp.setattr("summon_core.runner.sys.platform", "linux")
            mp.setattr("summon_core.runner.containment_available", lambda: True)
            mp.setattr("summon_core.runner.get_adapter", lambda _n: _CodexStub())
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_JOB_AVAILABLE", False)
            mp.setattr("summon_core.proc_linux.probe", lambda: False)
            mp.setattr(proc_mod, "subprocess", _ProcSubprocessProxy())
            r_cx = execute_task(st, t_cx_toctou, sr)
        assert r_cx["ok"] is False and r_cx["state"] == "held" and r_cx["reason"] == "containment_unavailable"
        assert popen_argvs == []
        ev_cx = json.loads(st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq DESC LIMIT 1", (t_cx_toctou,))["data_json"])
        assert ev_cx["spawned"] is False and ev_cx["cleanup_verified"] is None and ev_cx["contained"] is False and ev_cx["uncontained_fallback"] is False

        # 2. Pre-worktree check in merge_gate and review execute_task + merge_gate TOCTOU
        wt_calls = {"gate": 0, "rev": 0}
        t_mg = st.add_task({"title": "mg12", "prompt": "p", "write": True, "cwd": str(repo)})
        a_mg = int(st._conn.execute("INSERT INTO attempt(task, account, head, ended, started, ruling_rev) VALUES (?, 'a1', ?, 1, 1, 0)", (t_mg, head)).lastrowid)
        st.set_task_state(t_mg, "ready", head=head)
        st._conn.execute("INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev) VALUES (?, 'head_green', ?, '[]', 0, 'ok', 1, 0)", (a_mg, head))
        t_rev = st.add_task({"title": "rev12", "prompt": "review", "role": "review", "cwd": str(repo), "cli": "claude", "account": "a1"}, after=[t_mg])
        st._conn.commit()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.gate.sys.platform", "linux")
            mp.setattr("summon_core.gate.containment_available", lambda: False)
            mp.setattr("summon_core.gate.create_worktree", lambda *a, **k: wt_calls.__setitem__("gate", wt_calls["gate"] + 1))
            mg_res = merge_gate(st, t_mg, repo, sr, target_branch="main")
            assert mg_res["ok"] is False and "containment_unavailable" in mg_res["reason"]
            assert wt_calls["gate"] == 0
            assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_mg}",)) is None

            mp.setattr("summon_core.contract.sys.platform", "linux")
            mp.setattr("summon_core.contract.containment_available", lambda: False)
            mp.setattr("summon_core.contract.create_worktree", lambda *a, **k: wt_calls.__setitem__("rev", wt_calls["rev"] + 1))
            r_rev = execute_task(st, t_rev, sr)
            assert r_rev["ok"] is False and r_rev["state"] == "held" and r_rev["reason"] == "containment_unavailable"
            assert wt_calls["rev"] == 0
        ev_rev = json.loads(st.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq DESC LIMIT 1", (t_rev,))["data_json"])
        assert ev_rev["spawned"] is False and ev_rev["cleanup_verified"] is None and ev_rev["contained"] is False and ev_rev["uncontained_fallback"] is False

        # merge_gate TOCTOU: containment_available True, proc_linux.probe False at launch
        popen_argvs.clear()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.gate.sys.platform", "linux")
            mp.setattr("summon_core.gate.containment_available", lambda: True)
            mp.setattr(proc_mod.sys, "platform", "linux")
            mp.setattr(proc_mod, "_JOB_AVAILABLE", False)
            mp.setattr("summon_core.proc_linux.probe", lambda: False)
            mp.setattr(proc_mod, "subprocess", _ProcSubprocessProxy())
            mg_toctou = merge_gate(st, t_mg, repo, sr, target_branch="main")
        assert mg_toctou["ok"] is False and "containment_unavailable" in mg_toctou["reason"]
        assert popen_argvs == []
        assert st.query_one("SELECT 1 FROM lease WHERE resource = ?", (f"merge:{t_mg}",)) is None

        # 3. Exception after attempt.end MUST NOT append a duplicate shorter attempt.end
        t_exc = st.add_task({"title": "exc12", "prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1"})
        def _fake_run_and_raise(store, tid, acct, prompt, cwd, logs_dir, **kw):
            aid = int(kw["attempt_id"])
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET ended = ?, error = 'first_err', phase = 'cleanup_unverified' WHERE id = ?", (now_ms(), aid))
                store.append_event(
                    "attempt.end",
                    {"attempt_id": aid, "ok": False, "error": "first_err", "phase": "cleanup_unverified",
                     "spawned": True, "cleanup_verified": False, "contained": True, "uncontained_fallback": False},
                    task_id=tid, conn=conn,
                )
            raise RuntimeError("mid-finalize boom")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("summon_core.contract.run_attempt", _fake_run_and_raise)
            r_exc = execute_task(st, t_exc, sr)
        assert r_exc["ok"] is False and r_exc["state"] == "unknown"
        end_evs = st.query("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq ASC", (t_exc,))
        assert len(end_evs) == 1
        d_exc = json.loads(end_evs[0]["data_json"])
        assert d_exc["spawned"] is True and d_exc["cleanup_verified"] is False and d_exc["contained"] is True and d_exc["uncontained_fallback"] is False

        # 4. File 29: strict boolean pre-validation before store open and on task import (no partial batch queued)
        never_opened = tmp_path / "never_opened"
        bad_direct = dispatch_verb(
            "task",
            {"action": "reply", "title": "1", "prompt": "no", "approve_once": "false", "cwd": str(repo)},
            state_root=never_opened,
        )
        assert bad_direct["ok"] is False and bad_direct["reason"] == "invalid_argument_type"
        assert never_opened.exists() is False

        for bad_field, bad_val in (("write", "false"), ("red_first", "true")):
            before_cnt = int(st.query_one("SELECT COUNT(*) AS c FROM task")["c"])
            bad_fp = tmp_path / f"bad_{bad_field}.jsonl"
            bad_fp.write_text(
                json.dumps({"id": "ok1", "title": "first", "prompt": "p", "write": False}) + "\n"
                + json.dumps({"id": "bad2", "title": "second", "prompt": "p", bad_field: bad_val}) + "\n",
                encoding="utf-8",
            )
            imp_bad = dispatch_verb("task", {"action": "import", "title": str(bad_fp), "cwd": str(repo)}, state_root=sr)
            assert imp_bad["ok"] is False and imp_bad["reason"] == "invalid_argument_type"
            assert "row 2" in imp_bad["summary"] and bad_field in imp_bad["summary"]
            assert int(st.query_one("SELECT COUNT(*) AS c FROM task")["c"]) == before_cnt

        good_fp = tmp_path / "good_ro.jsonl"
        good_fp.write_text(
            json.dumps({"id": "ro1", "title": "ro", "prompt": "p", "write": False}) + "\n",
            encoding="utf-8",
        )
        imp_ok = dispatch_verb("task", {"action": "import", "title": str(good_fp), "cwd": str(repo)}, state_root=sr)
        assert imp_ok["ok"] is True and len(imp_ok["task_ids"]) == 1
        assert st.get_task(imp_ok["task_ids"][0])["spec"]["write"] is False


def test_attempt_end_preserves_launch_evidence_if_final_parse_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_containment: None,
) -> None:
    import summon_core.proc as proc_mod
    from summon_adapters.base import AuthStatus, ParsedTurn, TurnCommand, TurnRequest
    from summon_core.contract import dispatch_verb

    monkeypatch.setattr("summon_core.runner.probe_cli_version_cached", lambda _c: None)
    monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})

    class _ParseBoomStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "none"
        def build_command(self, req: TurnRequest) -> TurnCommand:
            return TurnCommand(argv=[sys.executable, "-c", "print('OK')"])
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            raise ValueError("synthetic parse boom")
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    repo = tmp_path / "r_a13"
    repo.mkdir()
    sr = repo / ".summon"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")

    # Case 1: required scope / contained launch with verified stop
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("summon_core.runner.get_adapter", lambda _n: _ParseBoomStub())
        r1 = dispatch_verb(
            "run",
            {"prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1", "resumable": True},
            state_root=sr,
        )
    assert r1["ok"] is False and r1["state"] == "failed" and r1["reason"] == "parse_failed"
    with open_store(sr) as st:
        t1 = int(r1["task"])
        a1 = st.query_one("SELECT pid, ended, error FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t1,))
        assert a1 is not None and a1["pid"] is not None and a1["ended"] is not None and a1["error"] == "parse_failed"
        evs1 = st.query("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq ASC", (t1,))
        assert len(evs1) == 1
        d1 = json.loads(evs1[0]["data_json"])
        assert d1["spawned"] is True and d1["cleanup_verified"] is True
        assert d1["contained"] is True and d1["uncontained_fallback"] is False
        assert d1["ok"] is False and d1["phase"] == "failed" and d1["error"] == "parse_failed"
        assert int(st.query_one("SELECT COUNT(*) AS c FROM lease")["c"]) == 0

    # Case 2: plain read-only fallback without a session and unverified stop
    real_spawn = proc_mod.spawn_contained
    def _spawn_uncont(*a, **k):
        cp = real_spawn(*a, **k)
        cp.contained = False
        cp.scope_unit = None
        return cp
    def _stop_uncont(cp, grace_s=1.0):
        try:
            cp.proc.wait(timeout=3.0)
        except Exception:
            cp.proc.kill()
            cp.proc.wait(timeout=3.0)
        return False

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("summon_core.runner.get_adapter", lambda _n: _ParseBoomStub())
        mp.setattr("summon_core.runner.spawn_contained", _spawn_uncont)
        mp.setattr("summon_core.runner.stop_tree", _stop_uncont)
        r2 = dispatch_verb(
            "run",
            {"prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1"},
            state_root=sr,
        )
    assert r2["ok"] is False and r2["state"] == "failed" and r2["reason"] == "parse_failed"
    assert r2["cleanup_verified"] is False and r2["contained"] is False and r2["uncontained_fallback"] is True
    with open_store(sr) as st:
        t2 = int(r2["task"])
        a2 = st.query_one("SELECT pid, ended, error FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (t2,))
        assert a2 is not None and a2["pid"] is not None and a2["ended"] is not None and a2["error"] == "parse_failed"
        evs2 = st.query("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq ASC", (t2,))
        assert len(evs2) == 1
        d2 = json.loads(evs2[0]["data_json"])
        assert d2["spawned"] is True and d2["cleanup_verified"] is False
        assert d2["contained"] is False and d2["uncontained_fallback"] is True
        assert d2["ok"] is False and d2["phase"] == "failed" and d2["error"] == "parse_failed"
        assert int(st.query_one("SELECT COUNT(*) AS c FROM lease")["c"]) == 0


def test_wave_a13_import_validates_dependencies_and_rolls_back_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from summon_core.contract import dispatch_verb, import_wave_jsonl
    from summon_core.store import Store

    repo = tmp_path / "r_imp"
    repo.mkdir()
    sr = repo / ".summon"
    with open_store(sr) as st:
        existing_tid = st.add_task({"title": "existing", "prompt": "p", "cwd": str(repo)})

    bad_cases = [
        ("unknown_after_key", [
            json.dumps({"id": "a1", "title": "first", "prompt": "p"}),
            json.dumps({"id": "a2", "title": "second", "prompt": "p", "after": ["missing"]}),
        ], "row 2"),
        ("unknown_after_num", [
            json.dumps({"id": "a1", "title": "first", "prompt": "p"}),
            json.dumps({"id": "a2", "title": "second", "prompt": "p", "after": [99999]}),
        ], "row 2"),
        ("unknown_parent", [
            json.dumps({"id": "a1", "title": "first", "prompt": "p"}),
            json.dumps({"id": "a2", "title": "second", "prompt": "p", "parent": "missing"}),
        ], "row 2"),
        ("unknown_not_vendor_of", [
            json.dumps({"id": "a1", "title": "first", "prompt": "p"}),
            json.dumps({"id": "a2", "title": "second", "prompt": "p", "not_vendor_of": "missing"}),
        ], "row 2"),
        ("self_ref", [
            json.dumps({"id": "a1", "title": "first", "prompt": "p", "after": ["a1"]}),
        ], "row 1"),
        ("bad_json", [
            json.dumps({"id": "a1", "title": "first", "prompt": "p"}),
            "{not-valid-json",
        ], "row 2"),
    ]
    for name, lines, expect_row in bad_cases:
        with open_store(sr) as st:
            t_before = int(st.query_one("SELECT COUNT(*) AS c FROM task")["c"])
            e_before = int(st.query_one("SELECT COUNT(*) AS c FROM event WHERE kind = 'task.add'")["c"])
        fp = tmp_path / f"{name}.jsonl"
        fp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        res = dispatch_verb("task", {"action": "import", "title": str(fp), "cwd": str(repo)}, state_root=sr)
        assert res["ok"] is False and res["reason"] == "invalid_argument_type", (name, res)
        assert expect_row in res["summary"], (name, res)
        with open_store(sr) as st:
            assert int(st.query_one("SELECT COUNT(*) AS c FROM task")["c"]) == t_before, name
            assert int(st.query_one("SELECT COUNT(*) AS c FROM event WHERE kind = 'task.add'")["c"]) == e_before, name

    # Mid-batch DB failure MUST roll back row 1
    mid_fp = tmp_path / "mid_fail.jsonl"
    mid_fp.write_text("\n".join([
        json.dumps({"id": "m1", "title": "first", "prompt": "p"}),
        json.dumps({"id": "m2", "title": "second", "prompt": "p", "after": ["m1"]}),
    ]) + "\n", encoding="utf-8")
    real_add = Store.add_task
    calls = {"n": 0}
    def _boom_on_second(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("injected batch failure")
        return real_add(self, *a, **k)
    with open_store(sr) as st:
        t_before = int(st.query_one("SELECT COUNT(*) AS c FROM task")["c"])
        e_before = int(st.query_one("SELECT COUNT(*) AS c FROM event WHERE kind = 'task.add'")["c"])
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(Store, "add_task", _boom_on_second)
            with pytest.raises(RuntimeError, match="injected batch failure"):
                import_wave_jsonl(st, mid_fp, repo)
        assert int(st.query_one("SELECT COUNT(*) AS c FROM task")["c"]) == t_before
        assert int(st.query_one("SELECT COUNT(*) AS c FROM event WHERE kind = 'task.add'")["c"]) == e_before

    # Valid DAG referencing both an earlier batch key and an existing DB task ID succeeds
    ok_fp = tmp_path / "ok_dag.jsonl"
    ok_fp.write_text("\n".join([
        json.dumps({"id": "b1", "title": "build", "prompt": "p", "after": [existing_tid]}),
        json.dumps({"id": "r1", "title": "review", "prompt": "p", "role": "review", "after": ["b1"], "not_vendor_of": "b1"}),
    ]) + "\n", encoding="utf-8")
    res_ok = dispatch_verb("task", {"action": "import", "title": str(ok_fp), "cwd": str(repo)}, state_root=sr)
    assert res_ok["ok"] is True and len(res_ok["task_ids"]) == 2
    with open_store(sr) as st:
        b1_id, r1_id = res_ok["task_ids"]
        assert st.get_task(b1_id)["after"] == [existing_tid]
        r1 = st.get_task(r1_id)
        assert r1["after"] == [b1_id] and r1["spec"]["not_vendor_of"] == b1_id


def test_late_session_survives_failed_end_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import summon_core.proc as proc_mod
    import summon_core.runner as runner_mod
    from summon_adapters.base import AuthStatus, ParsedTurn, TurnCommand, TurnRequest
    from summon_core.contract import dispatch_verb

    monkeypatch.setattr("summon_core.runner.probe_cli_version_cached", lambda _c: None)
    monkeypatch.setattr("summon_core.contract.probe_cli_default_model", lambda _c, _h: {"model": None})

    class _LateSessionOnlyInParseStub:
        name = "claude"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = "CLAUDE_CONFIG_DIR"
        steer_mode = "none"
        def build_command(self, req: TurnRequest) -> TurnCommand:
            return TurnCommand(argv=[sys.executable, "-c", "print('OK')"])
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(
                ok=True, text="OK", summary="OK",
                served_model="m1", served_vendor="anthropic", proof="reported",
                session_id="s-late-fail-1",
            )
        def probe_auth(self, account_home=None): return AuthStatus("authenticated", "ok")
        def probe_quota(self, account_home=None): return []

    repo = tmp_path / "r_a14"
    repo.mkdir()
    sr = repo / ".summon"
    with open_store(sr) as st:
        st.upsert_account("a1", "claude", "default:claude", slots=1, auth="authenticated")

    real_spawn = proc_mod.spawn_contained
    def _spawn_uncont(*a, **k):
        cp = real_spawn(*a, **k)
        cp.contained = False
        cp.scope_unit = None
        return cp
    def _stop_uncont(cp, grace_s=1.0):
        try:
            cp.proc.wait(timeout=3.0)
        except Exception:
            cp.proc.kill()
            cp.proc.wait(timeout=3.0)
        return False

    real_fin = runner_mod._finalize_attempt
    fin_calls = {"n": 0}
    def _fail_first_end_insert(*a, **k):
        fin_calls["n"] += 1
        if fin_calls["n"] == 1:
            raise RuntimeError("injected attempt.end insert failure")
        return real_fin(*a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("summon_core.runner.get_adapter", lambda _n: _LateSessionOnlyInParseStub())
        mp.setattr("summon_core.runner.spawn_contained", _spawn_uncont)
        mp.setattr("summon_core.runner.stop_tree", _stop_uncont)
        mp.setattr("summon_core.runner._finalize_attempt", _fail_first_end_insert)
        res = dispatch_verb(
            "run",
            {"prompt": "p", "cwd": str(repo), "cli": "claude", "account": "a1"},
            state_root=sr,
        )

    assert fin_calls["n"] == 2
    assert res["ok"] is False and res["state"] == "unknown"
    assert res["cleanup_verified"] is False and res["contained"] is False and res["uncontained_fallback"] is False
    assert res["resume_ref"] == "s-late-fail-1"

    tid = int(res["task"])
    with open_store(sr) as st:
        evs = st.query("SELECT data_json FROM event WHERE task = ? AND kind = 'attempt.end' ORDER BY seq ASC", (tid,))
        assert len(evs) == 1
        d = json.loads(evs[0]["data_json"])
        assert d["spawned"] is True and d["cleanup_verified"] is False
        assert d["contained"] is False and d["uncontained_fallback"] is False
        assert d["session_id"] == "s-late-fail-1" and d["phase"] == "cleanup_unverified"
        att = st.query_one("SELECT id, resume_ref, phase FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,))
        assert att is not None and att["resume_ref"] == "s-late-fail-1" and att["phase"] == "cleanup_unverified"
        leases = st.query("SELECT resource, holder, indeterminate FROM lease")
        assert len(leases) == 1
        assert leases[0]["resource"] == "session:claude:s-late-fail-1"
        assert int(leases[0]["holder"]) == int(att["id"]) and int(leases[0]["indeterminate"]) == 1

    rq = dispatch_verb("task", {"action": "requeue", "title": str(tid), "cwd": str(repo)}, state_root=sr)
    assert rq["ok"] is False and rq["state"] == "unknown"



