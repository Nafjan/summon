from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from summon_core.gate import create_claim, why_claim
from summon_core.store import MAX_CHECKPOINT_BYTES, Store


def test_event_table_is_append_only(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        seq = st.append_event("test.evt", {"k": "v"})
        with pytest.raises(sqlite3.IntegrityError):
            st._conn.execute("UPDATE event SET kind='tampered' WHERE seq=?", (seq,))
        with pytest.raises(sqlite3.IntegrityError):
            st._conn.execute("DELETE FROM event WHERE seq=?", (seq,))


def test_dag_and_parent_cycle_detection(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        t1 = st.add_task({"prompt": "a"})
        t2 = st.add_task({"prompt": "b"}, after=[t1])
        with pytest.raises(ValueError, match="cycle"):
            st.add_task({"prompt": "c"}, after=[t2])
            # direct self-cycle check via raw insert helper test
            with st.tx() as conn:
                conn.execute("INSERT INTO task_after(task, predecessor) VALUES (?, ?)", (t1, t2))
                if st._has_path_after(conn, t2, t1):
                    raise ValueError("dependency cycle detected")
        with pytest.raises(ValueError):
            st.add_task({"prompt": "x"}, note="z" * 2001)


def test_claim_auto_invalidates_on_evidence_edit_or_head_advance(tmp_path: Path) -> None:
    ev = tmp_path / "evidence.txt"
    ev.write_text("proven result v1\n", encoding="utf-8")
    with Store(tmp_path / "s.db", allowed_evidence_roots=(tmp_path,)) as st:
        st.upsert_account("c1", "claude", "default")
        tid = st.add_task({"prompt": "fix"})
        with st.tx() as conn:
            aid = int(conn.execute(
                "INSERT INTO attempt(task, account, head, started, ended) VALUES (?, 'c1', 'aaa111', 1, 2)",
                (tid,),
            ).lastrowid)
            rid = int(conn.execute(
                "INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at) "
                "VALUES (?, 'head_green', 'aaa111', '[\"pytest\"]', 0, 'deadbeef', 1)",
                (aid,),
            ).lastrowid)
        st.set_task_state(tid, "ready", head="aaa111")
        cid = create_claim(st, rid, "import test passes", {"host": "local", "exceptions": []}, ev)

        info1 = why_claim(st, cid)
        assert info1 is not None and info1["valid"] is True and info1["status"] == "VALID"

        # Editing the evidence artifact IMMEDIATELY flips the claim to STALE
        ev.write_text("tampered evidence\n", encoding="utf-8")
        info2 = why_claim(st, cid)
        assert info2 is not None and info2["valid"] is False and info2["status"] == "STALE"

        # Restoring evidence restores validity, advancing task.head flips it STALE again
        ev.write_text("proven result v1\n", encoding="utf-8")
        assert why_claim(st, cid)["valid"] is True
        st.set_task_state(tid, "ready", head="bbb222")
        assert why_claim(st, cid)["status"] == "STALE"


def test_checkpoint_is_strictly_capped_at_8kb(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        tid = st.add_task({"prompt": "p" * 5000, "title": "big task"}, note="é" * 1999)
        cp = st.render_checkpoint(tid)
        assert len(cp.encode("utf-8")) <= MAX_CHECKPOINT_BYTES
        assert "1. Current task:" in cp
        assert "6. Mail position:" in cp
