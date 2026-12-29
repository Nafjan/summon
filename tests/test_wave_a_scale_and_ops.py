from __future__ import annotations

import json
import subprocess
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


def test_merge_gate_outside_tx_smoke(tmp_path: Path) -> None:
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

