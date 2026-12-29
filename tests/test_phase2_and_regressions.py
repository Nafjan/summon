"""Regression tests for every Astra/Opus review defect + all Phase 2 features."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from summon_adapters import get_adapter, register_adapter
from summon_adapters.agy import parse_agy_usage
from summon_adapters.base import (
    AuthStatus,
    ParsedTurn,
    TurnCommand,
    TurnRequest,
    canonical_vendor,
    validate_selector,
)
from summon_adapters.openai_compat import OpenAICompatAdapter
from summon_core.capacity import add_quota_brake, admit, admit_and_reserve, sync_accounts_from_registry
from summon_core.contract import compact, execute_task, import_wave_jsonl, open_store
from summon_core.gate import bisect_fault, merge_gate, run_check
from summon_core.lease import acquire_lease, pick_next_queued, reconcile_expired_leases, renew_lease
from summon_core.proc import check_cmd_shim_safety, process_birth_token
from summon_core.runner import reconcile_running_attempts
from summon_core.store import Store, now_ms
from summon_setup.accounts import add_account
from summon_setup.advisor import advise
from summon_setup.installer import install_cli
from summon_setup.skill_install import install_pointer_skill
from summon_surfaces.mcp_server import handle_rpc


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text("from calc import add\ndef test_ok(): assert add(2, 3) == 5\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_account_sync_and_default_unique_profiles(tmp_path: Path) -> None:
    reg = tmp_path / "accounts.json"
    add_account("c-def", "claude", None, path=reg)
    add_account("x-def", "codex", None, path=reg)
    with Store(tmp_path / "s.db") as st:
        n = sync_accounts_from_registry(st, registry_path=reg)
        assert n == 2
        profs = {a["alias"]: a["profile"] for a in st.list_accounts()}
        assert profs["c-def"] == "default:claude"
        assert profs["x-def"] == "default:codex"


def test_reconcile_does_not_kill_live_supervisor_startup(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        st.upsert_account("c1", "claude", "default:claude", auth="authenticated")
        tid = st.add_task({"prompt": "hi"})
        sup = process_birth_token(os_pid := __import__("os").getpid())
        with st.tx() as conn:
            conn.execute(
                "INSERT INTO attempt(task, account, pid, supervisor, started) VALUES (?, 'c1', NULL, ?, ?)",
                (tid, sup, now_ms()),
            )
            conn.execute("UPDATE task SET state='running' WHERE id=?", (tid,))
        assert reconcile_running_attempts(st) == []
        assert st.get_task(tid)["state"] == "running"


def test_cmd_injection_and_vendor_substring_fixes() -> None:
    with pytest.raises(ValueError):
        validate_selector('gpt-6" & calc & "')
    if __import__("os").name == "nt":
        with pytest.raises(ValueError):
            check_cmd_shim_safety(["codex.CMD", '-c', 'x="y"&whoami'])
    assert canonical_vendor("solar-pro-2") is None
    assert canonical_vendor("openrouter/unknown-model") is None
    assert canonical_vendor("claude-opus-5-5-high") == "anthropic"
    assert canonical_vendor("coding-plan/deepseek-v4-pro") == "deepseek"
    assert canonical_vendor("gpt-6.3-astra") == "openai"


def test_agy_live_usage_schema_and_no_bogus_text_fallback() -> None:
    live = json.dumps({
        "status": "SUCCESS",
        "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"window": "weekly", "remaining_fraction": 0.7377, "reset_time": "2027-01-02T21:51:21Z"},
                {"window": "5h", "remaining_fraction": 0.9066, "reset_time": "2026-12-28T14:52:16Z"},
            ]}
        ]}},
    })
    wins = parse_agy_usage(live)
    assert len(wins) == 2
    assert wins[0].kind == "gemini:weekly" and abs(wins[0].remaining_pct - 73.77) < 0.05
    assert wins[1].kind == "gemini:5h" and wins[1].reset_at_ms is not None
    assert parse_agy_usage("90% used") == []


def test_not_vendor_excluded_preadmission_and_blocked_queue_no_starve(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        st.upsert_account("c1", "claude", "default:claude", auth="authenticated")
        st.upsert_account("x1", "codex", "default:codex", auth="authenticated")
        t = st.get_task(st.add_task({"prompt": "review", "not_vendor": "anthropic"}))
        d = admit(st, t, free_ram_mb=8000)
        assert d.action == "admit" and d.account == "x1"

        # Queue starvation: blocked task at front must NOT hide eligible later task
        b1 = st.add_task({"prompt": "waiter"})
        b2 = st.add_task({"prompt": "blocked"}, after=[b1], priority=10)
        st.set_task_state(b1, "held")
        ready_t = st.add_task({"prompt": "eligible"}, priority=0)
        picked = pick_next_queued(st, dispatch_index=0)
        picked_ids = [p["id"] for p in picked]
        assert b2 not in picked_ids and ready_t in picked_ids


def test_indeterminate_lease_never_reclaimed_and_expired_renew_rejected(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        st.upsert_account("c1", "claude", "default:claude")
        t1 = st.add_task({"prompt": "deploy", "side_effects": True})
        t2 = st.add_task({"prompt": "other"})
        with st.tx() as conn:
            a1 = int(conn.execute("INSERT INTO attempt(task, account, pid, birth, started) VALUES (?, 'c1', 999999, 'dead:1', 1)", (t1,)).lastrowid)
            a2 = int(conn.execute("INSERT INTO attempt(task, account, pid, birth, started) VALUES (?, 'c1', 999999, 'dead:2', 1)", (t2,)).lastrowid)
            fence = acquire_lease(st, "host:prod", a1, ttl_ms=1000, conn=conn)
            assert fence is not None
            conn.execute("UPDATE lease SET expires = 1 WHERE resource = 'host:prod'")
        assert renew_lease(st, "host:prod", a1, fence) is False
        rec = reconcile_expired_leases(st)
        assert t1 in rec["held_unknown"]
        assert acquire_lease(st, "host:prod", a2) is None  # STILL locked!


def test_prospective_merge_updates_target_ref_and_bisect_attributes_fault(tmp_path: Path, verified_containment) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    base_sha = _init_repo(repo)
    # Create a side branch commit that breaks test_calc.py
    subprocess.run(["git", "checkout", "-b", "feature"], cwd=repo, check=True, capture_output=True)
    (repo / "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "break add"], cwd=repo, check=True, capture_output=True)
    bad_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    (repo / "notes.txt").write_text("later\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "later commit"], cwd=repo, check=True, capture_output=True)
    tip_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    with open_store(state, evidence_roots=(state, repo)) as st:
        assert (state / ".gitignore").read_text(encoding="utf-8").strip() == "*"
        st.upsert_account("c1", "claude", "default:claude", auth="authenticated")
        tid = st.add_task({"prompt": "bad review"})
        with st.tx() as conn:
            aid = int(conn.execute(
                "INSERT INTO attempt(task, account, vendor, served, proof, head, started, ended) "
                "VALUES (?, 'c1', 'anthropic', 'claude-opus-5-5', 'reported', ?, 1, 2)",
                (tid, tip_sha),
            ).lastrowid)
            conn.execute(
                "INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at) "
                "VALUES (?, 'head_green', ?, '[\"ok\"]', 0, 'abc', 3)",
                (aid, tip_sha),
            )
        st.set_task_state(tid, "ready", head=tip_sha)
        # Prospective merge into refs/heads/main works EVEN THOUGH feature is checked out!
        mg = merge_gate(st, tid, repo, state, target_branch="main")
        assert mg["ok"] is True and mg["head"] == tip_sha
        main_now = subprocess.run(["git", "rev-parse", "refs/heads/main"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
        assert main_now == tip_sha

        # Fault bisect pinpoints exact introducing commit `bad_sha` & finds the PASS receipt
        fb = bisect_fault(st, repo, state, tip_sha, [sys.executable, "-m", "pytest", "-q", "test_calc.py"], good_sha=base_sha)
        assert fb["ok"] is True
        assert fb["introducing_commit"] == bad_sha
        assert len(fb["escaped_receipts"]) == 1 and fb["escaped_receipts"][0]["served_vendor"] == "anthropic"


def test_openai_compat_local_mock_and_payg_guard() -> None:
    ad = OpenAICompatAdapter()
    with pytest.raises(ValueError, match="allow_payg"):
        ad.build_command(TurnRequest(prompt="hi", cwd=".", model="gpt-4o",
                                     policy={"base_url": "https://api.openai.com/v1"}))

    class _H(BaseHTTPRequestHandler):
        def do_POST(self):
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.dumps({"model": "qwen2.5-coder", "choices": [{"message": {"content": "pong"}}], "usage": {"total_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args): return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cmd = ad.build_command(TurnRequest(prompt="ping", cwd=".", model="qwen2.5-coder",
                                           policy={"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}))
        p = subprocess.run(cmd.argv, input=cmd.stdin_text, capture_output=True, text=True, timeout=10)
        parsed = ad.parse_output(p.stdout, p.stderr, p.returncode)
        assert parsed.ok and parsed.text == "pong" and parsed.served_vendor == "alibaba" and parsed.proof == "reported"
    finally:
        srv.shutdown()
        srv.server_close()


def test_installer_advisor_pointer_skill_and_mcp_notifications(tmp_path: Path) -> None:
    # Installer defaults to dry-run, requires --yes with --apply
    dry = install_cli("codex")
    assert dry["dry_run"] is True and "argv" in dry and "curl" not in dry["command_display"].lower()
    refused = install_cli("codex", apply=True, yes=False)
    assert refused["ok"] is False and refused["dry_run"] is True

    # Advisor refuses stale >30-day catalog pricing
    stale_cat = tmp_path / "cat.json"
    stale_cat.write_text(json.dumps({"verified_at": "2020-01-01T00:00:00Z", "max_age_days": 30,
                                     "profiles": [{"id": "p1", "workload": "coding", "summary": "s", "billing_mode": "sub", "monthly_price_usd": 20}]}))
    adv = advise(workload="coding", catalog_path=stale_cat)
    assert adv["catalog_stale"] is True and adv["options"][0]["monthly_price_usd"] is None

    # Pointer skill installer copies < 10 KB, zero tests/scripts
    fake_home = tmp_path / "home"
    sk = install_pointer_skill("claude", home_dir=fake_home, apply=True)
    assert sk["ok"] is True and sk["total_bytes"] < 10000
    installed = fake_home / ".claude" / "skills" / "summon"
    assert (installed / "SKILL.md").exists() and not list(installed.rglob("test_*.py"))

    # MCP notifications return None; compact() blocks reserved-key overwrite
    assert handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert handle_rpc({"jsonrpc": "2.0", "method": "tools/list"}) is None  # no id = notification
    c = compact("run", ok=True, summary="ok", extra={"ok": False, "custom": 1})
    assert c["ok"] is True and c["custom"] == 1


def test_task_import_jsonl_and_wave_dag(tmp_path: Path) -> None:
    wf = tmp_path / "wave.jsonl"
    wf.write_text("\n".join([
        json.dumps({"id": "b1", "prompt": "build", "write": True}),
        json.dumps({"id": "r1", "prompt": "review", "role": "review", "after": ["b1"], "not_vendor_of": "b1"}),
    ]), encoding="utf-8")
    with Store(tmp_path / "s.db") as st:
        ids = import_wave_jsonl(st, wf, tmp_path)
        assert len(ids) == 2
        r1 = st.get_task(ids[1])
        assert r1["after"] == [ids[0]] and r1["spec"]["not_vendor_of"] == ids[0]


def test_postfix_migration_payg_string_and_exact_model_guard(tmp_path: Path) -> None:
    import sqlite3
    # 1. Upgrading an old 0eabe75 schema without supervisor/indeterminate/auth_expires_ms works
    db = tmp_path / "old.db"
    c = sqlite3.connect(str(db))
    c.executescript(
        "CREATE TABLE account(alias TEXT PRIMARY KEY, cli TEXT NOT NULL, profile TEXT NOT NULL UNIQUE, slots INTEGER NOT NULL, auth TEXT NOT NULL, quota_json TEXT NOT NULL, policy_json TEXT NOT NULL);"
        "CREATE TABLE task(id INTEGER PRIMARY KEY, parent INTEGER, state TEXT NOT NULL, spec_json TEXT NOT NULL, priority INTEGER NOT NULL, created INTEGER NOT NULL, due INTEGER, head TEXT, reason TEXT, note TEXT NOT NULL);"
        "CREATE TABLE attempt(id INTEGER PRIMARY KEY, task INTEGER NOT NULL, account TEXT NOT NULL, asked TEXT, served TEXT, vendor TEXT, proof TEXT NOT NULL, base TEXT, head TEXT, resume_ref TEXT, pid INTEGER, birth TEXT, started INTEGER NOT NULL, ended INTEGER, error TEXT, result_json TEXT);"
        "CREATE TABLE lease(resource TEXT PRIMARY KEY, holder INTEGER NOT NULL, fence INTEGER NOT NULL, expires INTEGER NOT NULL);"
        "CREATE TABLE gate_receipt(id INTEGER PRIMARY KEY, attempt INTEGER NOT NULL, stage TEXT NOT NULL, sha TEXT NOT NULL, argv_json TEXT NOT NULL, exit_code INTEGER NOT NULL, log_sha256 TEXT NOT NULL, at INTEGER NOT NULL);"
        "CREATE TABLE claim(id INTEGER PRIMARY KEY, receipt INTEGER NOT NULL, sentence TEXT NOT NULL, scope_json TEXT NOT NULL, evidence_ref TEXT NOT NULL, evidence_sha256 TEXT NOT NULL);"
        "CREATE VIEW claim_status AS SELECT 1 AS valid;"
    )
    c.close()
    with Store(db) as st:
        assert st.query("SELECT id FROM attempt WHERE supervisor IS NULL") == []
        assert st.query("SELECT resource FROM lease WHERE indeterminate = 0") == []

    # 2. String "false" must NOT authorize paid remote endpoint
    ad = OpenAICompatAdapter()
    with pytest.raises(ValueError, match="allow_payg"):
        ad.build_command(TurnRequest(prompt="hi", cwd=".", model="gpt-4o",
                                     policy={"base_url": "https://api.openai.com/v1", "allow_payg": "false"}))

    # 3. Failing build_command inside execute_task closes attempt cleanly (zero stranded running tasks)
    class _FailBuild:
        name = "fail-build"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = None
        def build_command(self, req: TurnRequest) -> TurnCommand:
            raise RuntimeError("boom in build_command")
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(False, "", "")
        def probe_auth(self, account_home: str | None = None) -> AuthStatus:
            return AuthStatus("authenticated")
        def probe_quota(self, account_home: str | None = None):
            return []

    register_adapter(_FailBuild())
    with Store(tmp_path / "strand.db") as st:
        st.upsert_account("fb1", "fail-build", "default:fail-build", auth="authenticated")
        tid = st.add_task({"prompt": "hi", "cwd": str(tmp_path), "cli": "fail-build"})
        res = execute_task(st, tid, tmp_path / "st")
        assert res["ok"] is False and res["state"] == "failed"
        assert st.query("SELECT id FROM attempt WHERE ended IS NULL") == []

    # 4. exact_model=True fails closed when served_model mismatches asked model
    class _Mismatch:
        name = "mismatch-cli"
        supports_read_only = True
        isolation_level = "verified"
        home_env_var = None
        def build_command(self, req: TurnRequest) -> TurnCommand:
            return TurnCommand(argv=[sys.executable, "-c", "print('ok')"], stdin_text=req.prompt)
        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(True, "ok", "ok", served_model="other-model", served_vendor="openai", proof="reported")
        def probe_auth(self, account_home: str | None = None) -> AuthStatus:
            return AuthStatus("authenticated")
        def probe_quota(self, account_home: str | None = None):
            return []

    register_adapter(_Mismatch())
    with Store(tmp_path / "exact.db") as st:
        st.upsert_account("mm1", "mismatch-cli", "default:mismatch-cli", auth="authenticated")
        tid = st.add_task({"prompt": "hi", "cwd": str(tmp_path), "cli": "mismatch-cli",
                           "model": "wanted-model", "exact_model": True})
        res = execute_task(st, tid, tmp_path / "st2")
        assert res["ok"] is False and res["state"] == "failed" and "exact_model mismatch" in res["summary"]

    # 5. Reconciling crashed side_effects attempt pins lease indeterminate even if ended later
    with Store(tmp_path / "pin.db") as st:
        st.upsert_account("c1", "claude", "default:claude")
        t1 = st.add_task({"prompt": "deploy", "side_effects": True})
        t2 = st.add_task({"prompt": "other"})
        with st.tx() as conn:
            a1 = int(conn.execute("INSERT INTO attempt(task, account, pid, birth, started) VALUES (?, 'c1', 999999, 'dead:1', 1)", (t1,)).lastrowid)
            a2 = int(conn.execute("INSERT INTO attempt(task, account, pid, birth, started) VALUES (?, 'c1', 999999, 'dead:2', 1)", (t2,)).lastrowid)
            acquire_lease(st, "host:deploy", a1, ttl_ms=1000, conn=conn)
        assert t1 in reconcile_running_attempts(st)
        st._conn.execute("UPDATE lease SET expires = 1 WHERE resource = 'host:deploy'")
        reconcile_expired_leases(st)
        assert acquire_lease(st, "host:deploy", a2) is None
