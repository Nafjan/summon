from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from summon_adapters import register_adapter
from summon_adapters.base import AuthStatus, ParsedTurn, QuotaWindow, TurnCommand, TurnRequest
from summon_core.contract import execute_task
from summon_core.gate import verify_independence
from summon_core.runner import reconcile_running_attempts
from summon_core.store import Store


class _MockFixAdapter:
    name = "mock-fixer"
    supports_read_only = True
    isolation_level = "verified"
    home_env_var = None

    def build_command(self, req: TurnRequest) -> TurnCommand:
        script = (
            "import pathlib, sys; "
            "_ = sys.stdin.read(); "
            "p = pathlib.Path('calc.py'); "
            "p.write_text('def add(a, b): return a + b\\n', encoding='utf-8') if p.exists() else None; "
            "print('fixed add')"
        )
        return TurnCommand(argv=[sys.executable, "-c", script], stdin_text=req.prompt)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        return ParsedTurn(
            ok=exit_code == 0,
            text=stdout.strip(),
            summary=stdout.strip(),
            served_model="mock-v1",
            served_vendor="mockvendor",
            proof="reported",
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        return AuthStatus("authenticated")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        return []


def _make_buggy_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text("from calc import add\ndef test_add(): assert add(2, 3) == 5\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "buggy"], cwd=repo, check=True, capture_output=True)


def test_end_to_end_run_write_check_red_first(tmp_path: Path, verified_containment) -> None:
    register_adapter(_MockFixAdapter())
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _make_buggy_repo(repo)
    with Store(state / "summon.db", allowed_evidence_roots=(state, repo)) as st:
        st.upsert_account("m1", "mock-fixer", "default", auth="authenticated")
        tid = st.add_task({
            "prompt": "fix add()",
            "cwd": str(repo),
            "write": True,
            "red_first": True,
            "check": [sys.executable, "-m", "pytest", "-q", "test_calc.py"],
            "cli": "mock-fixer",
        })
        res = execute_task(st, tid, state, repo_cwd=repo)
        assert res["ok"] is True
        assert res["state"] == "ready"
        assert res["gate_passed"] is True
        assert res["exit_code"] == 0
        assert res["served_vendor"] == "mockvendor"
        assert res["proof"] == "reported"

        stages = {r["stage"]: r["exit_code"] for r in st.query("SELECT stage, exit_code FROM gate_receipt")}
        assert stages["base_red"] != 0
        assert stages["head_green"] == 0


def test_unchecked_read_only_ends_done(tmp_path: Path) -> None:
    register_adapter(_MockFixAdapter())
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _make_buggy_repo(repo)
    with Store(state / "summon.db") as st:
        st.upsert_account("m1", "mock-fixer", "default:mock-fixer", auth="authenticated")
        tid = st.add_task({"prompt": "look around", "cwd": str(repo), "write": False, "cli": "mock-fixer"})
        res = execute_task(st, tid, state, repo_cwd=repo)
        assert res["ok"] is True
        assert res["state"] == "done"
        assert res["gate_passed"] is None


def test_red_first_fails_when_base_already_passes(tmp_path: Path, verified_containment) -> None:
    register_adapter(_MockFixAdapter())
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _make_buggy_repo(repo)
    # Replace test with one that already passes on buggy base
    (repo / "test_calc.py").write_text("def test_noop(): assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "noop test"], cwd=repo, check=True, capture_output=True)
    with Store(state / "summon.db") as st:
        st.upsert_account("m1", "mock-fixer", "default:mock-fixer", auth="authenticated")
        tid = st.add_task({
            "prompt": "fix", "cwd": str(repo), "write": True, "red_first": True,
            "check": [sys.executable, "-m", "pytest", "-q", "test_calc.py"], "cli": "mock-fixer",
        })
        res = execute_task(st, tid, state, repo_cwd=repo)
        assert res["ok"] is False and res["state"] == "failed" and "red_first" in res["summary"]


def test_crashed_running_attempt_reconciles_to_unknown(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        st.upsert_account("m1", "claude", "default")
        tid = st.add_task({"prompt": "deploy", "side_effects": True})
        with st.tx() as conn:
            conn.execute(
                "INSERT INTO attempt(task, account, pid, birth, started) VALUES (?, 'm1', 999999, 'dead:0', 1)",
                (tid,),
            )
            conn.execute("UPDATE task SET state='running' WHERE id=?", (tid,))
        marked = reconcile_running_attempts(st)
        assert marked == [tid]
        assert st.get_task(tid)["state"] == "unknown"


def test_independence_rejects_same_served_vendor_even_across_clis(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        st.upsert_account("c1", "claude", "p1")
        st.upsert_account("a1", "agy", "p2")
        maker = st.add_task({"prompt": "build"})
        reader = st.add_task({"prompt": "review"})
        with st.tx() as conn:
            conn.execute(
                "INSERT INTO attempt(task, account, served, vendor, proof, started, ended) "
                "VALUES (?, 'c1', 'claude-opus-5-5', 'anthropic', 'reported', 1, 2)",
                (maker,),
            )
            bad_reader = int(conn.execute(
                "INSERT INTO attempt(task, account, served, vendor, proof, started, ended) "
                "VALUES (?, 'a1', 'claude-opus-5-5-high', 'anthropic', 'reported', 3, 4)",
                (reader,),
            ).lastrowid)
            good_reader = int(conn.execute(
                "INSERT INTO attempt(task, account, served, vendor, proof, started, ended) "
                "VALUES (?, 'a1', 'gemini-4-neon-xhigh', 'google', 'reported', 5, 6)",
                (reader,),
            ).lastrowid)
        ok_bad, reason_bad = verify_independence(st, maker, bad_reader)
        assert not ok_bad and "same served vendor" in reason_bad
        ok_good, _ = verify_independence(st, maker, good_reader)
        assert ok_good
