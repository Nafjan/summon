from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from summon_core import proc_darwin, proc_linux
from summon_core.lease import acquire_lease, reconcile_expired_leases
from summon_core.proc import verify_descendants_dead
from summon_core.runner import reconcile_running_attempts
from summon_core.store import SCHEMA_REV, Store, now_ms


def test_wave0_schema_rev4_and_stubs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    if hasattr(proc_linux, "_cached"):
        monkeypatch.setattr(proc_linux, "_cached", None)
    assert SCHEMA_REV >= 4
    assert proc_linux.probe() is False
    assert proc_linux.unit_dead("summon-test.scope") is False
    assert proc_linux.stop_scope("summon-test.scope") is False
    assert proc_darwin.process_birth_token(12345) is None
    assert verify_descendants_dead(12345, "win:12345:1") is False

    # Migrate a rev-3 DB to rev-4 preserving data and adding new columns
    db = tmp_path / "rev3.db"
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE account(alias TEXT PRIMARY KEY, cli TEXT NOT NULL, profile TEXT NOT NULL UNIQUE)")
    c.execute("CREATE TABLE task(id INTEGER PRIMARY KEY, parent INTEGER, state TEXT NOT NULL DEFAULT 'queued', spec_json TEXT NOT NULL, created INTEGER NOT NULL)")
    c.execute("CREATE TABLE attempt(id INTEGER PRIMARY KEY, task INTEGER NOT NULL, account TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER)")
    c.execute("PRAGMA user_version = 3")
    c.commit()
    c.close()

    with Store(db) as st:
        assert int(st.query_one("PRAGMA user_version")[0]) == SCHEMA_REV
        cols = {r[1] for r in st.query("PRAGMA table_info(attempt)")}
        assert {"scope_unit", "launch_state", "cli_version", "error_sig"} <= cols


def test_wave0_spawning_crash_fails_closed(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        st.upsert_account("c1", "claude", "default:claude")
        t1 = st.add_task({"prompt": "spawn crash"})
        t2 = st.add_task({"prompt": "other"})
        aid1 = int(
            st._conn.execute(
                """INSERT INTO attempt(task, account, started, supervisor, scope_unit, launch_state)
                   VALUES (?, 'c1', ?, 'dead:1', 'summon-abcd1234-a1-deadbeef.scope', 'spawning')""",
                (t1, now_ms()),
            ).lastrowid
        )
        aid2 = int(
            st._conn.execute(
                "INSERT INTO attempt(task, account, started) VALUES (?, 'c1', ?)",
                (t2, now_ms()),
            ).lastrowid
        )
        st.set_task_state(t1, "running")
        acquire_lease(st, "wt:spawn", aid1)
        st._conn.execute("UPDATE lease SET expires = 0 WHERE holder = ?", (aid1,))
        # Lease cannot be stolen while launch_state='spawning' without pid/birth proof
        assert acquire_lease(st, "wt:spawn", aid2) is None
        # reconcile_expired_leases pins indeterminate=1 rather than releasing
        rec = reconcile_expired_leases(st)
        assert t1 in rec["held_unknown"]
        assert int(st.query_one("SELECT indeterminate FROM lease WHERE holder = ?", (aid1,))["indeterminate"]) == 1

        # Fresh spawning attempt caught by reconcile_running_attempts also pins indeterminate=1
        t3 = st.add_task({"prompt": "spawn crash 2"})
        aid3 = int(
            st._conn.execute(
                """INSERT INTO attempt(task, account, started, supervisor, scope_unit, launch_state)
                   VALUES (?, 'c1', ?, 'dead:2', 'summon-abcd1234-a3-deadbeef.scope', 'spawning')""",
                (t3, now_ms()),
            ).lastrowid
        )
        st.set_task_state(t3, "running")
        acquire_lease(st, "wt:spawn2", aid3)
        assert t3 in reconcile_running_attempts(st)
        assert int(st.query_one("SELECT indeterminate FROM lease WHERE holder = ?", (aid3,))["indeterminate"]) == 1
